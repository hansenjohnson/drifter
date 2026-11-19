"""Summarise the wfb-ng link over distance, from field test recordings.

    uv run tdoa-linkreport ~/Documents/2026-11-20-fieldtest/metrics.csv
    uv run tdoa-linkreport run1/metrics.csv run2/metrics.csv --bin 250 --png link.png

Reads the per-second metrics.csv files the field test GUI records (Record) and prints, for each
distance band: how many seconds were spent there, the audio packet loss (packets lost / packets
sent, over the band), the share of seconds with any audio, median latency, median signal strength
and SNR. Seconds without a distance (no GPS) are summarised on their own line. A recording of several
buoys (the unit column) gets a table per buoy, and --unit picks one. --png draws loss and signal
against distance, a colour per buoy.
"""

from __future__ import annotations

import argparse
import csv
import math
from pathlib import Path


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


def summary(rows: list[dict]) -> dict:
    """Loss, coverage, latency, signal and SNR over some seconds."""
    pkts = [_f(r.get("pkts")) for r in rows]
    got = sum(p or 0 for p in pkts)
    lost = sum(_f(r.get("lost")) or 0 for r in rows)
    med = lambda k: _median([x for r in rows if (x := _f(r.get(k))) is not None])
    return {
        "loss_pct": 100 * lost / (got + lost) if got + lost else None,
        "audio_pct": 100 * sum(1 for p in pkts if p) / len(rows) if rows else None,
        "latency_ms": med("latency_ms"),
        "rssi": med("rssi"),
        "snr": med("snr"),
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


def units(rows: list[dict]) -> list[str]:
    """The buoys in these rows, in order of appearance ("" for recordings from before the unit column)."""
    return list(dict.fromkeys(r.get("unit") or "" for r in rows))


def by_unit(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    return [(u, [r for r in rows if (r.get("unit") or "") == u]) for u in units(rows)]


def report(rows: list[dict], width: float) -> str:
    parts = by_unit(rows)
    if len(parts) > 1:
        return "\n\n".join(f"unit {u}:\n{_table(rs, width)}" for u, rs in parts)
    return _table(rows, width)


def _table(rows: list[dict], width: float) -> str:
    fmt = lambda v, f: "-" if v is None else format(v, f)
    head = f"{'distance':>14} {'secs':>5} {'loss':>7} {'audio':>6} {'latency':>9} {'signal':>8} {'SNR':>6}"
    lines = [head, "-" * len(head)]
    for label, rs in bands(rows, width) + [("all", rows)]:
        s = summary(rs)
        lines.append(f"{label:>14} {len(rs):>5} {fmt(s['loss_pct'], '6.1f'):>6}% {fmt(s['audio_pct'], '5.0f'):>5}% "
                     f"{fmt(s['latency_ms'], '6.0f'):>6} ms {fmt(s['rssi'], '4.0f'):>4} dBm {fmt(s['snr'], '3.0f'):>3} dB")
    lines.append("loss: audio packets lost over the band (after FEC); audio: seconds with any audio; "
                 "signal, SNR: medians")
    return "\n".join(lines)


def plot(rows: list[dict], width: float, path: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(8, 7), sharex=True)
    parts = by_unit(rows)
    for (u, urows), colour in zip(parts, ("#29b6f6", "#ec407a", "#9ccc65", "#ffa726") * 8):
        label = f"unit {u}" if len(parts) > 1 else None
        pts = [(_f(r.get("distance_m")), _f(r.get("rssi"))) for r in urows]
        pts = [(d, s) for d, s in pts if d is not None and s is not None]
        if pts:
            ax2.scatter(*zip(*pts), s=4, alpha=0.4, color=colour, label=label)
        xs, ys = [], []
        for _, rs in bands([r for r in urows if _f(r.get("distance_m")) is not None], width):
            s = summary(rs)
            if s["loss_pct"] is not None:
                xs.append(_median([_f(r["distance_m"]) for r in rs]))
                ys.append(s["loss_pct"])
        if xs:
            ax1.plot(xs, ys, "o-", color=colour, label=label)
    if len(parts) > 1:
        for ax in (ax1, ax2):
            ax.legend()
    ax1.set_ylabel("audio packet loss (%)")
    ax2.set_ylabel("signal (dBm)")
    ax2.set_xlabel("distance (m)")
    for ax in (ax1, ax2):
        ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=120)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-linkreport", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("metrics", nargs="+", help="metrics.csv files from the field test GUI")
    ap.add_argument("--bin", type=float, default=100.0, help="distance band width (m)")
    ap.add_argument("--png", help="also plot loss and signal against distance to this file")
    ap.add_argument("--unit", help="only this buoy (unit id), from a recording of several")
    a = ap.parse_args(argv)
    missing = [p for p in a.metrics if not Path(p).exists()]
    if missing:
        ap.error(f"no such file: {', '.join(missing)}")
    rows = load(a.metrics)
    if a.unit:
        rows = [r for r in rows if r.get("unit") == a.unit]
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
