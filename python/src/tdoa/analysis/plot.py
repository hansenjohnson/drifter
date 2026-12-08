"""Spectrogram plots for reviewing detections."""

from __future__ import annotations

from collections.abc import Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.patches import Rectangle
from scipy import signal

from .detect import Detection, spectrogram_db

COLORS = {"upcall": "#00e5ff", "transient": "#ff4081"}


def _spec(x: np.ndarray, fs: float, fmax: float, decimate: int):
    y = signal.resample_poly(x, 1, decimate) if decimate > 1 else x
    fs_d = fs / decimate
    nper = int(2 ** np.ceil(np.log2(0.12 * fs_d)))
    f, t, S = spectrogram_db(y, fs_d, nper, max(1, nper // 8), 0, fmax)
    return f, t, S - np.median(S, axis=1, keepdims=True)


def plot_file(x: np.ndarray, fs: float, dets: Sequence[Detection], out: str, title: str = "",
              fmax: float = 1000.0) -> None:
    """Whole-file spectrogram with detection boxes."""
    f, t, S = _spec(x, fs, fmax, max(1, int(fs // (2.5 * fmax))))
    fig, ax = plt.subplots(figsize=(18, 4))
    ax.pcolormesh(t, f, S, vmin=0, vmax=25, shading="auto", cmap="magma", rasterized=True)
    for d in dets:
        ax.add_patch(Rectangle((d.start / fs, d.f_low), (d.end - d.start) / fs, d.f_high - d.f_low,
                               fill=False, lw=1, ec=COLORS.get(d.kind, "w")))
    ax.set(xlabel="Time in file (s)", ylabel="Frequency (Hz)", title=title, ylim=(0, fmax))
    fig.tight_layout()
    fig.savefig(out, dpi=80)
    plt.close(fig)


def plot_snippets(x: np.ndarray, fs: float, dets: Sequence[Detection], out: str, title: str = "",
                  pad_s: float = 1.5, fmax: float = 500.0, ncols: int = 4) -> None:
    """Grid of zoomed spectrograms, one per detection, with the refined onset marked."""
    if not dets:
        return
    nrows = int(np.ceil(len(dets) / ncols))
    fig, axs = plt.subplots(nrows, ncols, figsize=(4 * ncols, 2.6 * nrows), squeeze=False)
    for ax in axs.flat[len(dets):]:
        ax.axis("off")
    for ax, d in zip(axs.flat, dets):
        lo = max(0, d.start - int(pad_s * fs))
        hi = min(len(x), d.end + int(pad_s * fs))
        f, t, S = _spec(x[lo:hi], fs, fmax, max(1, int(fs // (2.5 * fmax))))
        t = t + lo / fs
        ax.pcolormesh(t, f, S, vmin=0, vmax=25, shading="auto", cmap="magma", rasterized=True)
        ax.add_patch(Rectangle((d.start / fs, d.f_low), (d.end - d.start) / fs, d.f_high - d.f_low,
                               fill=False, lw=1, ec=COLORS.get(d.kind, "w")))
        ax.axvline(d.onset / fs, color="w", lw=0.8, ls="--")
        ax.set_ylim(0, fmax)
        ax.set_title(f"{d.kind} {d.peak / fs:.2f}s  score {d.score:.1f}", fontsize=8)
        ax.tick_params(labelsize=7)
    fig.suptitle(title, fontsize=9)
    fig.tight_layout()
    fig.savefig(out, dpi=70)
    plt.close(fig)
