"""Compare the Wi-Fi (wfb-ng) and 900 MHz (RFD900x) links over distance, from field test recordings.

    uv run tdoa-linkreport ~/Documents/2026-11-20-fieldtest/metrics.csv
    uv run tdoa-linkreport run1/metrics.csv run2/metrics.csv --bin 250 --png links.png

Reads the per-second metrics.csv files the field test GUI records (Record, with --rfd for the 900 MHz
link) and prints, for each distance band: how many seconds were spent there, and for each link its
audio packet loss (packets lost / packets sent, over the band), the share of seconds with any audio,
median latency and median signal strength (and, at 900 MHz, the noise floor). Seconds without a
distance (no GPS) are summarised on their own line. --png draws loss and signal against distance.
"""

from __future__ import annotations

import argparse
import csv
import math
from pathlib import Path

LINKS = (("Wi-Fi", ""), ("900 MHz", "rfd_"))


def _f(v: str | None) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def load(paths: list[str]) -> list[dict]:
    rows = []
    for p in paths:
        with open(p, newline="") as f:
            rows += list(csv.DictReader(f))
    return rows


def link_summary(rows: list[dict], prefix: str) -> dict | None:
    """Loss, coverage, latency and signal of one link over some seconds (None if it wasn't recorded)."""
    pkts = [_f(r.get(prefix + "pkts")) for r in rows]
    if all(p is None for p in pkts):
        return None
    got = sum(p or 0 for p in pkts)
    lost = sum(_f(r.get(prefix + "lost")) or 0 for r in rows)
    return {
        "loss_pct": 100 * lost / (got + lost) if got + lost else None,
        "audio_pct": 100 * sum(1 for p in pkts if p) / len(rows),
        "latency_ms": _median([x for r in rows if (x := _f(r.get(prefix + "latency_ms"))) is not None]),
        "rssi": _median([x for r in rows if (x := _f(r.get(prefix + "rssi"))) is not None]),
        "noise": _median([x for r in rows if (x := _f(r.get(prefix + "noise"))) is not None]) if prefix else None,
    }


def bands(rows: list[dict], width: float) -> list[tuple[str, list[dict]]]:
    by: dict[int, list[dict]] = {}
    nodist = []
    for r in rows:
        d = _f(r.get("distance_m"))
        if d is None:
            nodist.append(r)
        else:
            by.setdefault(int(d // width), []).append(r)
    out = [(f"{k * width:.0f}-{(k + 1) * width:.0f} m", by[k]) for k in sorted(by)]
    if nodist:
        out.append(("no distance", nodist))
    return out


def _cell(s: dict | None) -> str:
    if s is None:
        return f"{'-':>34}"
    fmt = lambda v, f: "-" if v is None else format(v, f)
    sig = fmt(s["rssi"], ".0f") + ("/" + fmt(s["noise"], ".0f") if s["noise"] is not None else "")
    return (f"{fmt(s['loss_pct'], '6.1f'):>6}% {fmt(s['audio_pct'], '4.0f'):>4}% "
            f"{fmt(s['latency_ms'], '6.0f'):>6} ms {sig:>9}")


def report(rows: list[dict], width: float) -> str:
    links = [(name, p) for name, p in LINKS if link_summary(rows, p) is not None]
    head = f"{'distance':>14} {'secs':>5}  " + "  ".join(f"{name + ': loss, audio, latency, dBm':>34}" for name, _ in links)
    lines = [head, "-" * len(head)]
    for label, rs in bands(rows, width) + [("all", rows)]:
        lines.append(f"{label:>14} {len(rs):>5}  " + "  ".join(_cell(link_summary(rs, p)) for _, p in links))
    lines.append("loss: audio packets lost over the band; audio: seconds with any audio; "
                 "dBm: median signal (900 MHz: /noise floor)")
    return "\n".join(lines)


def plot(rows: list[dict], width: float, path: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(8, 7), sharex=True)
    for (name, p), colour in zip(LINKS, ("#29b6f6", "#ec407a")):
        pts = [(_f(r.get("distance_m")), _f(r.get(p + "rssi"))) for r in rows]
        pts = [(d, s) for d, s in pts if d is not None and s is not None]
        if pts:
            ax2.scatter(*zip(*pts), s=4, alpha=0.4, color=colour, label=name)
        xs, ys = [], []
        for label, rs in bands([r for r in rows if _f(r.get("distance_m")) is not None], width):
            s = link_summary(rs, p)
            if s and s["loss_pct"] is not None:
                xs.append(_median([_f(r["distance_m"]) for r in rs]))
                ys.append(s["loss_pct"])
        if xs:
            ax1.plot(xs, ys, "o-", color=colour, label=name)
    ax1.set_ylabel("audio packet loss (%)")
    ax2.set_ylabel("signal (dBm)")
    ax2.set_xlabel("distance (m)")
    for ax in (ax1, ax2):
        ax.grid(alpha=0.3)
        ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=120)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-linkreport", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("metrics", nargs="+", help="metrics.csv files from the field test GUI")
    ap.add_argument("--bin", type=float, default=100.0, help="distance band width (m)")
    ap.add_argument("--png", help="also plot loss and signal against distance to this file")
    a = ap.parse_args(argv)
    missing = [p for p in a.metrics if not Path(p).exists()]
    if missing:
        ap.error(f"no such file: {', '.join(missing)}")
    rows = load(a.metrics)
    if not rows:
        print("no rows")
        return 1
    print(report(rows, a.bin))
    if a.png:
        plot(rows, a.bin, a.png)
        print(f"plot: {a.png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
