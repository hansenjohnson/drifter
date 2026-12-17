"""Score localization on a field test's strike list: where each strike was located against where it was made.

    uv run python scripts/fieldtest_score.py ../data/fieldtest-2026-12-17 \
        ../data/fieldtest-2026-12-17/analysis/strikes_deployed.csv --sound-speed 1481 \
        --out ../data/fieldtest-2026-12-17/analysis/scores.csv --plot scores.png

The strike list comes from fieldtest_strikes.py. Each strike is located twice:
  search  the review GUI's path: search.find from the strike's box on its unit, then locate.locate
  onset   the strike list's first-arrival onsets as delays (every drifter that heard it), then locate.solve
Both use the drifters' GPS positions at the strike, --sound-speed +- --sound-speed-tol and --gps-sigma.

Truth is the strike list's lat/lon (the dinghy's GPS, e.g. a watch); while a drifter rode in the dinghy
(the "aboard" column) its own GPS is a second truth (truth "aboard"), with the same kind of receiver as the
other drifters.

Per strike and method (CSV): drifters used, fix or bearing ("bounded"), the fix and its 95% ellipse, its
distance from each truth, whether each truth is inside the 95% ellipse, whether an alternative ("also fits")
fix is closer, the plane-wave bearing and its error against the truth's bearing from the drifters' centroid
(and whether that is within 2 sigma), and chi2 per degree of freedom. The summary gives these per strike
set (the strike list's window).
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from collections import OrderedDict
from datetime import datetime, timezone

import numpy as np

from tdoa.analysis import io, locate, search
from tdoa.analysis.session import Session, distance_m, to_local

CHI2_95_2D = 5.991


def ptime(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()


def onset_obs(row: dict, units: list[str], c: float, tol: float, gps_sigma: float, clock_sigma: float):
    """Observations from the strike list's onsets and positions (reference: the row's unit)."""
    have = [u for u in units if row.get(f"onset_U{u}") and row.get(f"lat_U{u}")]
    ref = row["unit"] if row["unit"] in have else (have[0] if have else None)
    if ref is None or len(have) < 2:
        return None
    order = [ref] + [u for u in have if u != ref]
    t = {u: ptime(row[f"onset_U{u}"]) for u in order}
    pick = 2e-5  # onset picks on a sharp strike: ~1 sample
    var = clock_sigma ** 2 + (gps_sigma / c) ** 2 + pick ** 2
    return locate.Observations(order, {u: (float(row[f"lat_U{u}"]), float(row[f"lon_U{u}"])) for u in order},
                               {u: t[u] - t[ref] for u in order}, {u: var for u in order}, t[ref], c, tol)


def compass(dx: float, dy: float) -> float:
    return math.degrees(math.atan2(dx, dy)) % 360


def score(loc: locate.LocateResult, truths: dict[str, tuple[float, float]]) -> dict:
    out = {"status": loc.status}
    if not loc.ok or loc.obs is None:
        return out
    out["units"] = "".join(loc.obs.units)
    out["n_units"] = len(loc.obs.units)
    out["aperture_m"] = round(loc.aperture_m, 1)
    out["centroid_lat"], out["centroid_lon"] = f"{loc.origin[0]:.7f}", f"{loc.origin[1]:.7f}"
    out["bounded"] = int(loc.bounded)
    out["ambiguous"] = int(loc.ambiguous)
    f = loc.best
    if f is not None:
        out["fix_lat"], out["fix_lon"] = f"{f.lat:.7f}", f"{f.lon:.7f}"
        out["semi_major_m"], out["semi_minor_m"] = round(f.semi_major_m, 1), round(f.semi_minor_m, 1)
        if loc.dof > 0:
            out["chi2_per_dof"] = round(f.chi2 / loc.dof, 2)
    if math.isfinite(loc.bearing_deg):
        out["bearing_deg"], out["bearing_sigma_deg"] = round(loc.bearing_deg, 1), round(loc.bearing_sigma_deg, 1)
    for name, tr in truths.items():
        x, y = to_local(tr, loc.origin)
        out[f"range_{name}_m"] = round(float(math.hypot(x, y)), 1)
        if f is not None:
            out[f"err_{name}_m"] = round(distance_m((f.lat, f.lon), tr), 1)
            d = np.array([x - f.x, y - f.y])
            try:
                m2 = float(d @ np.linalg.solve(f.cov, d)) if np.all(np.isfinite(f.cov)) else math.nan
            except np.linalg.LinAlgError:
                m2 = math.nan
            out[f"in95_{name}"] = int(m2 <= CHI2_95_2D) if math.isfinite(m2) else ""
            if len(loc.fixes) > 1:
                alt = min(distance_m((g.lat, g.lon), tr) for g in loc.fixes[1:])
                out[f"alt_closer_{name}"] = int(alt < out[f"err_{name}_m"])
        if math.isfinite(loc.bearing_deg):
            e = (loc.bearing_deg - compass(x, y) + 180) % 360 - 180
            out[f"bearing_err_{name}_deg"] = round(e, 1)
            out[f"bearing_ok_{name}"] = int(abs(e) <= 2 * loc.bearing_sigma_deg)
    return out


def summarize(rows: list[dict], methods: list[str], truths: list[str]) -> None:
    sets = OrderedDict()
    for r in rows:
        sets.setdefault(r["window"], []).append(r)
    for m in methods:
        print(f"\n=== {m}")
        print(f"{'set':22s} {'n':>3s} {'located':>7s} {'fixes':>5s} " + " ".join(
            f"{'err ' + t + ' med/90%':>20s} {'in95':>5s} {'bearing err med':>15s}" for t in truths))
        for name, rs in list(sets.items()) + [("all", rows)]:
            rs = [r for r in rs if r["method"] == m]
            ok = [r for r in rs if r.get("status") == "ok"]
            fx = [r for r in ok if r.get("bounded") == 1]
            cells = []
            for t in truths:
                e = [r[f"err_{t}_m"] for r in fx if f"err_{t}_m" in r]
                inn = [r[f"in95_{t}"] for r in fx if r.get(f"in95_{t}") != "" and f"in95_{t}" in r]
                be = [abs(r[f"bearing_err_{t}_deg"]) for r in ok if f"bearing_err_{t}_deg" in r]
                cells.append(f"{(f'{np.median(e):.0f} / {np.percentile(e, 90):.0f} m (' + str(len(e)) + ')') if e else '-':>20s} "
                             f"{(f'{np.mean(inn):.0%}') if inn else '-':>5s} "
                             f"{(f'{np.median(be):.1f}°') if be else '-':>15s}")
            print(f"{name[:22]:22s} {len(rs):3d} {len(ok):7d} {len(fx):5d} " + " ".join(cells))


def plot(path: str, rows: list[dict], strikes: list[dict], session: Session) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Ellipse

    sets = list(OrderedDict.fromkeys(r["window"] for r in strikes))
    n = len(sets)
    cols = min(n, 4)
    fig, axs = plt.subplots(math.ceil(n / cols), cols, figsize=(4.6 * cols, 4.6 * math.ceil(n / cols)), squeeze=False)
    origin = (float(strikes[0]["lat"]), float(strikes[0]["lon"]))
    colors = {"search": "#1f77b4", "onset": "#d62728"}
    for ax, name in zip(axs.flat, sets):
        st = [s for s in strikes if s["window"] == name]
        pts = []
        for s in st:  # drifters at each strike
            for u in session.units:
                if s.get(f"lat_U{u}"):
                    x, y = to_local((float(s[f"lat_U{u}"]), float(s[f"lon_U{u}"])), origin)
                    ax.plot(x, y, "s", color="0.4", ms=4)
                    pts.append((x, y))
                    if s is st[-1]:
                        ax.annotate(f"U{u}", (x, y), xytext=(4, 4), textcoords="offset points", fontsize=8)
            tx, ty = to_local((float(s["lat"]), float(s["lon"])), origin)
            ax.plot(tx, ty, "*", color="k", ms=9, zorder=5)
            pts.append((tx, ty))
        for r in rows:
            if r["window"] != name or r.get("status") != "ok":
                continue
            if r.get("bounded") != 1:  # a bearing: a ray from the drifters' centroid out past the truth
                if "bearing_deg" in r and r["bearing_sigma_deg"] < 30:
                    x0, y0 = to_local((float(r["centroid_lat"]), float(r["centroid_lon"])), origin)
                    th = math.radians(r["bearing_deg"])
                    L = 1.3 * r.get("range_gpx_m", 200)
                    ax.plot([x0, x0 + L * math.sin(th)], [y0, y0 + L * math.cos(th)], "-", color=colors[r["method"]],
                            lw=0.6, alpha=0.6)
                continue
            x, y = to_local((float(r["fix_lat"]), float(r["fix_lon"])), origin)
            col = colors[r["method"]]
            ax.plot(x, y, "o", color=col, ms=4, alpha=0.8)
            sm, sn = r["semi_major_m"], r["semi_minor_m"]
            if math.isfinite(sm) and sm < 500:
                ax.add_patch(Ellipse((x, y), 2 * sm, 2 * sn, angle=90 - r["_major_bearing"], fill=False, ec=col,
                                     lw=0.5, alpha=0.5))
        pts = np.array(pts)
        cx, cy = pts.mean(0)
        half = max(np.ptp(pts[:, 0]), np.ptp(pts[:, 1]), 60) * 0.75
        ax.set_xlim(cx - half, cx + half)
        ax.set_ylim(cy - half, cy + half)
        ax.set_aspect("equal")
        ax.set_title(name, fontsize=9)
        ax.grid(alpha=0.3)
    for ax in axs.flat[n:]:
        ax.axis("off")
    axs.flat[0].plot([], [], "*", color="k", label="truth (dinghy GPS)")
    axs.flat[0].plot([], [], "s", color="0.4", label="drifters")
    for m, c in colors.items():
        axs.flat[0].plot([], [], "o", color=c, label=f"fix ({m})")
    axs.flat[0].plot([], [], "-", color="0.3", lw=0.6, label="bearing (range unknown)")
    axs.flat[0].legend(fontsize=7, loc="lower left")
    fig.suptitle("Strike fixes against the truth (local metres; 95% ellipses)", fontsize=11)
    fig.tight_layout()
    fig.savefig(path, dpi=110)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("root", help="folder holding the drifters' recordings")
    ap.add_argument("strikes", help="strike list from fieldtest_strikes.py")
    ap.add_argument("--sound-speed", type=float, default=1481.0)
    ap.add_argument("--sound-speed-tol", type=float, default=10.0)
    ap.add_argument("--gps-sigma", type=float, default=3.0, help="per-drifter GPS error, m (default 3)")
    ap.add_argument("--method", choices=search.METHODS, default="whiten", help="search filtering")
    ap.add_argument("--methods", default="search,onset", help="which to score (default search,onset)")
    ap.add_argument("--out", required=True, help="per-strike scores CSV")
    ap.add_argument("--plot", help="map of fixes against the truth, one panel per strike set")
    a = ap.parse_args(argv)

    methods = a.methods.split(",")
    session = Session(io.scan(a.root))
    src = search.SessionSource(session)
    sset = search.Settings(a.method, a.sound_speed, a.sound_speed_tol)
    lset = locate.Settings(gps_sigma_m=a.gps_sigma)
    with open(a.strikes, newline="") as f:
        strikes = [r for r in csv.DictReader(f) if r.get("lat")]
    units = session.units
    rows = []
    for s in strikes:
        truths = {"gpx": (float(s["lat"]), float(s["lon"]))}
        aboard = s.get("aboard", "").split()
        if aboard and s.get(f"lat_U{aboard[0]}"):
            truths["aboard"] = (float(s[f"lat_U{aboard[0]}"]), float(s[f"lon_U{aboard[0]}"]))
        for m in methods:
            if m == "search":
                t0 = search.parse_time(s["start"])
                sel = search.Selection(s["unit"], t0, t0 + float(s["length"]), float(s["f_low"]), float(s["f_high"]))
                loc = locate.locate(search.find(src, sel, sset), src, lset)
            else:
                clock = max((session.clock(r).uncertainty_s for r in session.recordings
                             if session.clock(r) and session.clock(r).t0 <= ptime(s["t_strike"]) <= session.clock(r).t_end),
                            default=50e-3)
                obs = onset_obs(s, units, a.sound_speed, a.sound_speed_tol, a.gps_sigma, clock)
                loc = locate.solve(obs, lset) if obs else locate.LocateResult("too few onsets")
            r = {"strike": int(s["strike"]), "window": s["window"], "t_strike": s["t_strike"], "method": m,
                 "aboard": " ".join(aboard)} | score(loc, truths)
            r["_major_bearing"] = loc.best.major_bearing_deg if loc.ok and loc.best else math.nan
            rows.append(r)
    keys = list(OrderedDict.fromkeys(k for r in rows for k in r if not k.startswith("_")))
    with open(a.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    truths = ["gpx"] + (["aboard"] if any("err_aboard_m" in r for r in rows) else [])
    print(f"{len(strikes)} strikes; c = {a.sound_speed:g} ± {a.sound_speed_tol:g} m/s, GPS sigma {a.gps_sigma:g} m. "
          "err: fix to truth (fixes only), in95: truth inside the 95% ellipse, bearing err: plane-wave bearing "
          "vs the truth's bearing from the drifters' centroid (all located)")
    summarize(rows, methods, truths)
    if a.plot:
        plot(a.plot, rows, strikes, session)
        print(f"\nwrote {a.plot}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
