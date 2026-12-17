"""Map of a field test's strikes, coloured by how well each was located (from fieldtest_score.py's output).

    uv run python scripts/fieldtest_strike_map.py ../data/fieldtest-2026-12-17/analysis/strikes_deployed.csv \
        ../data/fieldtest-2026-12-17/analysis/scores_search_onset.csv --out strike_accuracy.png

One panel per strike set (the strike list's window), in metres around the set's strikes: each strike at
its true position (the dinghy's GPS), a thin line to where it was located, drifters as grey squares. A last
panel counts each category per set. Categories:
    accurate        a fix within --good metres of the truth (filled circle, green)
    heading only    the range is unknown: a bearing, drawn as a ray from the drifters' centroid (triangle, blue)
    less accurate   a fix --good to --bad metres off (diamond, orange)
    way off         a fix more than --bad metres off, or not located (cross, red)
Colour is never the only cue: each category has its own marker (green and red are hard to tell apart for
deuteranopes).
"""

from __future__ import annotations

import argparse
import csv
import math
from collections import OrderedDict
from datetime import datetime, timezone

import numpy as np

from tdoa.analysis.session import to_local

INK, INK_2, GRID, AXIS = "#0b0b0b", "#5c5c5c", "#e7e7e7", "#c2c2c2"
CATS = OrderedDict([
    ("accurate", dict(color="#0aac23", marker="o", size=46)),
    ("heading only", dict(color="#2370cd", marker="^", size=50)),
    ("less accurate", dict(color="#f18a59", marker="D", size=36)),
    ("way off", dict(color="#dc3c3d", marker="X", size=60)),
])


def category(score: dict, good: float, bad: float) -> str:
    if score.get("status") != "ok":
        return "way off"
    if score.get("bounded") != "1":
        return "heading only"
    e = float(score["err_gpx_m"])
    return "accurate" if e <= good else "less accurate" if e <= bad else "way off"


def hhmm(iso: str) -> str:
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).strftime("%H:%M")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("strikes")
    ap.add_argument("scores")
    ap.add_argument("--method", default="search", help="which scored method to show (default search)")
    ap.add_argument("--good", type=float, default=5.0, help="accurate within this, m (default 5)")
    ap.add_argument("--bad", type=float, default=15.0, help="way off beyond this, m (default 15)")
    ap.add_argument("--title", default="Where each pipe strike was located")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    plt.rcParams.update({"font.size": 9, "text.color": INK, "axes.labelcolor": INK_2, "xtick.color": INK_2,
                         "ytick.color": INK_2, "axes.edgecolor": AXIS, "axes.linewidth": 0.8})

    with open(a.strikes, newline="") as f:
        strikes = {int(r["strike"]): r for r in csv.DictReader(f) if r.get("lat")}
    with open(a.scores, newline="") as f:
        scores = {int(r["strike"]): r for r in csv.DictReader(f) if r["method"] == a.method}
    sets: OrderedDict[str, list[int]] = OrderedDict()
    for k, s in strikes.items():
        sets.setdefault(s["window"], []).append(k)
    units = sorted({k[len("lat_U"):] for s in strikes.values() for k in s if k.startswith("lat_U")})

    n = len(sets) + 1
    cols = 4
    rows = math.ceil(n / cols)
    fig, axs = plt.subplots(rows, cols, figsize=(4.2 * cols, 4.3 * rows + 0.6), squeeze=False)
    counts = OrderedDict()
    for ax, (name, ks) in zip(axs.flat, sets.items()):
        origin = (float(strikes[ks[0]]["lat"]), float(strikes[ks[0]]["lon"]))
        xy = lambda lat, lon: tuple(float(v) for v in to_local((float(lat), float(lon)), origin))
        pts = []
        cnt = OrderedDict((c, 0) for c in CATS)
        # drifters: their median position over the set's strikes
        for u in units:
            have = [strikes[k] for k in ks if strikes[k].get(f"lat_U{u}")]
            if have:
                x, y = xy(np.median([float(r[f"lat_U{u}"]) for r in have]),
                          np.median([float(r[f"lon_U{u}"]) for r in have]))
                ax.scatter(x, y, marker="s", s=42, color="#8a8a8a", edgecolor="white", linewidth=1.5, zorder=3)
                ax.annotate(f"U{u}", (x, y), xytext=(5, 4), textcoords="offset points", color=INK_2, fontsize=8)
                pts.append((x, y))
        for k in ks:
            s, sc = strikes[k], scores.get(k, {})
            cat = category(sc, a.good, a.bad)
            cnt[cat] += 1
            spec = CATS[cat]
            tx, ty = xy(s["lat"], s["lon"])
            pts.append((tx, ty))
            if cat == "heading only" and sc.get("bearing_deg"):
                cx, cy = xy(sc["centroid_lat"], sc["centroid_lon"])
                th = math.radians(float(sc["bearing_deg"]))
                L = 1.15 * math.hypot(tx - cx, ty - cy)
                ax.plot([cx, cx + L * math.sin(th)], [cy, cy + L * math.cos(th)], color=spec["color"], lw=0.8,
                        alpha=0.45, zorder=1)
            elif sc.get("fix_lat"):
                fx, fy = xy(sc["fix_lat"], sc["fix_lon"])
                ax.plot([tx, fx], [ty, fy], color=spec["color"], lw=1.0, alpha=0.7, zorder=2)
                ax.scatter(fx, fy, s=8, color=spec["color"], zorder=2)
            ax.scatter(tx, ty, marker=spec["marker"], s=spec["size"], color=spec["color"], edgecolor="white",
                       linewidth=1.2, zorder=4)
        truth = np.array([xy(strikes[k]["lat"], strikes[k]["lon"]) for k in ks])
        moving = max(np.ptp(truth[:, 0]), np.ptp(truth[:, 1])) > 50
        counts[name] = (hhmm(strikes[ks[0]]["t_strike"]) + (" moving" if moving else ""), cnt)
        p = np.array(pts)
        cx, cy = (p.min(0) + p.max(0)) / 2  # the middle of everything, not the mean (the strikes outnumber drifters)
        half = max(np.ptp(p[:, 0]), np.ptp(p[:, 1]), 80) * 0.6
        ax.set_xlim(cx - half, cx + half)
        ax.set_ylim(cy - half, cy + half)
        ax.set_aspect("equal")
        ax.grid(color=GRID, lw=0.6)
        ax.set_axisbelow(True)
        for sp in ("top", "right"):
            ax.spines[sp].set_visible(False)
        t0, t1 = hhmm(strikes[ks[0]]["t_strike"]), hhmm(strikes[ks[-1]]["t_strike"])
        good = cnt["accurate"]
        ax.set_title(f"{t0}{'–' + t1 if t1 != t0 else ''} UTC · {len(ks)} strikes"
                     + (" · dinghy moving" if moving else ""), loc="left", fontsize=10, fontweight="bold", pad=18)
        ax.text(0.0, 1.015, ", ".join(f"{v} {c}" for c, v in cnt.items() if v), transform=ax.transAxes,
                fontsize=8, color=INK_2, va="bottom", ha="left")
        ax.tick_params(labelsize=7)
        ax.set_xlabel("m east", fontsize=7)
        ax.set_ylabel("m north", fontsize=7)

    # summary: counts per set, stacked, with a 2 px surface gap between segments
    axs_left = list(axs.flat)[len(sets):]
    ax = axs_left[0]
    labels = [t.replace(" moving", " UTC, moving") if "moving" in t else f"{t} UTC" for t, _ in counts.values()]
    y = np.arange(len(labels))[::-1]
    left = np.zeros(len(labels))
    for c, spec in CATS.items():
        v = np.array([cnt[c] for _, cnt in counts.values()], float)
        ax.barh(y, v, left=left, color=spec["color"], edgecolor="white", linewidth=2, height=0.62)
        for yi, li, vi in zip(y, left, v):
            if vi >= 2:
                ax.text(li + vi / 2, yi, f"{int(vi)}", ha="center", va="center", fontsize=8,
                        color="#ffffff")
        left += v
    ax.set_yticks(y, labels, fontsize=8)
    ax.set_xlabel("strikes", fontsize=8)
    ax.set_title("Per strike set", loc="left", fontsize=10, fontweight="bold")
    ax.grid(axis="x", color=GRID, lw=0.6)
    ax.set_axisbelow(True)
    for sp in ("top", "right", "left"):
        ax.spines[sp].set_visible(False)
    ax.tick_params(axis="y", length=0)
    for ax in axs_left[1:]:
        ax.axis("off")

    total = OrderedDict((c, sum(cnt[c] for _, cnt in counts.values())) for c in CATS)
    handles = [Line2D([], [], marker=s["marker"], color=s["color"], linestyle="none", markersize=8,
                      markeredgecolor="white", label=f"{c} ({total[c]})") for c, s in CATS.items()]
    handles.append(Line2D([], [], marker="s", color="#8a8a8a", linestyle="none", markersize=7, label="drifter"))
    fig.legend(handles=handles, loc="upper right", ncol=5, frameon=False, fontsize=9, bbox_to_anchor=(0.995, 0.985))
    fig.suptitle(a.title, x=0.01, ha="left", fontsize=13, fontweight="bold", y=0.985)
    fig.text(0.01, 0.945, f"Each strike is drawn where it was made (the dinghy's GPS), with a line to where it was "
                          f"located. Accurate: within {a.good:g} m. Less accurate: {a.good:g}–{a.bad:g} m. "
                          f"Way off: over {a.bad:g} m. Heading only: the range couldn't be found, so a bearing "
                          f"is drawn from the drifters' centre.", fontsize=8.5, color=INK_2)
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(a.out, dpi=130, facecolor="white")
    print(f"wrote {a.out}: " + ", ".join(f"{v} {c}" for c, v in total.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
