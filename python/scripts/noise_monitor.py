#!/usr/bin/env python3
"""Live supply-noise monitor for the LT3042 hydrophone-supply bench test (test 1).

Follows the WAV file the buoy's recorder is writing (over ssh), so the recorder, the live
stream and the wfb-ng transmitter keep running and loading the power bank as in a
deployment. It does not open the ADC itself.

Phases:
  1. baseline  : the jig's XLR is unplugged; records the ADC's own floor (--baseline s)
  2. plug      : prints "PLUG THE XLR IN NOW" and waits for the file OUT/PLUGGED to appear
                 (or Enter in a terminal; with --auto-plug, also a jump in level)
  3. settle    : waits for the coupling capacitor to settle (no clipping, steady level)
  4. measure   : records the supply through the coupling capacitor (--measure s)
  5. report    : band RMS and PSD, connected vs baseline, plus tones that rose above the
                 baseline. Saves baseline.wav, connected.wav, psd.csv, psd.png, report.txt.

The ADC gain for input 1 is raised to --gain (mixer steps: -12 dB + 0.5 dB x step) for the
test and restored on exit; input 2 (PPS) is left as it is.

    uv run python scripts/noise_monitor.py --host admin@drifter2.local --out ../data/noise_tests/<name>

Results of earlier runs are kept in data/noise_tests/.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import select
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
from scipy import signal
from scipy.ndimage import median_filter

# Runs on the Pi: follows the newest recorder WAV and sends framed messages on stdout:
# b"INFO" + len + json  (on start and on each file switch), b"DATA" + len + raw S16LE frames.
REMOTE = r'''
import glob, json, os, struct, sys, time
root = sys.argv[1]
out = sys.stdout.buffer
def send(kind, payload):
    out.write(kind + struct.pack("<I", len(payload)) + payload); out.flush()
def dirnum(d):
    try: return int(os.path.basename(d)[4:])
    except ValueError: return -1
def newest():
    dirs = sorted(glob.glob(root + "/dep_*"), key=dirnum)
    if not dirs: return None
    w = sorted(glob.glob(dirs[-1] + "/*.wav"))
    return w[-1] if w else None
def header(path):
    with open(path, "rb") as f: h = f.read(4096)
    if h[:4] != b"RIFF" or h[8:12] != b"WAVE": return None
    i, fmt = 12, None
    while i + 8 <= len(h):
        cid = h[i:i+4]; sz = struct.unpack("<I", h[i+4:i+8])[0]
        if cid == b"fmt ": fmt = struct.unpack("<HHIIHH", h[i+8:i+24])
        if cid == b"data": return i + 8, fmt
        i += 8 + sz + (sz & 1)
    return None
waited = False
while True:
    p = newest()
    if p and header(p): break
    if not waited:
        send(b"INFO", json.dumps({"waiting": "no recorder wav yet under " + root}).encode()); waited = True
    time.sleep(1)
first = True
while True:
    off, fmt = header(p)
    ch, rate, bits = fmt[1], fmt[2], fmt[5]
    fb = ch * bits // 8
    size = os.path.getsize(p)
    pos = off + ((size - off) // fb) * fb if first else off   # first file: start live
    first = False
    send(b"INFO", json.dumps({"file": p, "rate": rate, "channels": ch, "bits": bits}).encode())
    f = open(p, "rb"); f.seek(pos); last = time.time()
    while True:
        size = os.path.getsize(p)
        n = ((size - pos) // fb) * fb
        if n > 0:
            n = min(n, 65536 // fb * fb)
            data = f.read(n); pos += len(data); last = time.time()
            send(b"DATA", data); continue
        time.sleep(0.05)
        if time.time() - last > 1.0:
            q = newest()
            if q and q != p and header(q):
                f.close(); p = q; break
            last = time.time() - 0.5   # recheck for a new file twice a second
'''

BANDS = [(10, 100), (100, 1000), (1000, 10000), (10000, 20000), (10, 20000)]
FS_VRMS_0DB = 2.1   # PCM1863 single-ended full scale at 0 dB PGA (datasheet value; unverified for this board)


def ssh(host: str, cmd: str) -> str:
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd], capture_output=True, text=True, timeout=30)
    return r.stdout.strip()


def get_gain(host: str) -> tuple[int, int]:
    out = ssh(host, "amixer -D sysdefault cget name='ADC Capture Volume'")
    for line in out.splitlines():
        if ": values=" in line:
            a, b = line.split("=")[1].split(",")
            return int(a), int(b)
    raise RuntimeError(f"could not read ADC gain:\n{out}")


def set_gain(host: str, left: int, right: int) -> None:
    ssh(host, f"amixer -D sysdefault cset name='ADC Capture Volume' {left},{right} >/dev/null")


def band_rms(f: np.ndarray, psd: np.ndarray, lo: float, hi: float) -> float:
    m = (f >= lo) & (f < hi)
    return float(np.sqrt(np.trapezoid(psd[m], f[m]))) if m.sum() > 1 else 0.0


def db(x: float) -> float:
    return 20 * np.log10(max(x, 1e-12))


def window_peaks(x: np.ndarray, n: int) -> np.ndarray:
    k = len(x) // n
    return np.abs(x[: k * n]).reshape(k, n).max(axis=1) if k else np.array([np.abs(x).max()])


def label_tone(f: float) -> str:
    tags = []
    for base, name in ((25.0, "25 Hz comb: wfb-ng 40 ms packets"), (50.0, "50 Hz mains"),
                       (60.0, "60 Hz mains")):
        n = round(f / base)
        if n >= 1 and abs(f - n * base) <= 1.5:
            tags.append(f"{n}x{base:g} ({name})")
    return "; ".join(tags)


class Stream:
    """Reads the remote follower's framed output on a thread."""

    def __init__(self, host: str, root: str):
        self.proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", host, "python3", "-u", "-", root],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(REMOTE.encode()); self.proc.stdin.close()
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        rd = self.proc.stdout
        while True:
            head = rd.read(8)
            if len(head) < 8:
                self.q.put(("EOF", None)); return
            kind, n = head[:4], struct.unpack("<I", head[4:])[0]
            payload = rd.read(n)
            self.q.put((kind.decode(), payload))

    def close(self) -> None:
        self.proc.kill()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="admin@drifter2.local")
    ap.add_argument("--root", default="/external/drifter", help="recorder data root on the Pi")
    ap.add_argument("--channel", type=int, default=0, help="0 = input 1 (left), 1 = input 2")
    ap.add_argument("--gain", type=int, default=104, help="ADC gain step for the test (104 = +40 dB)")
    ap.add_argument("--baseline", type=float, default=60, help="seconds of baseline (XLR unplugged)")
    ap.add_argument("--measure", type=float, default=60, help="seconds of measurement (XLR plugged)")
    ap.add_argument("--block", type=float, default=5, help="seconds per status line")
    ap.add_argument("--auto-plug", action="store_true",
                    help="also take a jump in level as the plug-in (off by default: probing the input fools it)")
    ap.add_argument("--wait", type=float, default=900, help="max seconds to wait for the plug-in")
    ap.add_argument("--out", default="", help="output directory (default: noise_test_<time>)")
    ap.add_argument("--baseline-from", metavar="DIR",
                    help="reuse DIR/baseline.wav (or a .wav path) as the reference and start with the XLR already in")
    ap.add_argument("--reanalyze", metavar="DIR", help="redo the report from DIR/baseline.wav and connected.wav")
    a = ap.parse_args()

    if a.reanalyze:
        import soundfile as sf
        d = Path(a.reanalyze)
        b, rate = sf.read(d / "baseline.wav", dtype="float32")
        c, _ = sf.read(d / "connected.wav", dtype="float32")
        report(a, d, rate, a.gain / 2 - 12, {"baseline": [b], "measure": [c]}, None, print, None)
        return 0

    out = Path(a.out or f"noise_test_{time.strftime('%Y%m%d_%H%M%S')}")
    out.mkdir(parents=True, exist_ok=True)
    plugged_marker = out / "PLUGGED"
    status_file = out / "STATUS"

    def say(msg: str) -> None:
        print(msg, flush=True)
        with open(out / "monitor.log", "a") as fh:
            fh.write(msg + "\n")

    def status(s: str) -> None:
        status_file.write_text(s + "\n")

    orig = get_gain(a.host)
    right = orig[1]
    load = ssh(a.host, "for s in deploy stream wfb-tx; do echo $s=$(systemctl is-active $s); done; "
                       "pgrep -f '[r]ecorder.py' >/dev/null && echo recorder=running || echo recorder=stopped")
    say(f"output: {out.resolve()}")
    say(f"ADC gain was {orig}; setting input 1 to step {a.gain} ({a.gain / 2 - 12:+.1f} dB), input 2 kept at {right}")
    say("buoy load state: " + ", ".join(load.split()))
    set_gain(a.host, a.gain if a.channel == 0 else orig[0], a.gain if a.channel == 1 else right)
    gain_db = a.gain / 2 - 12

    st = Stream(a.host, a.root)
    rate = ch = None
    buf = np.zeros(0, dtype=np.float32)
    phases: dict[str, list[np.ndarray]] = {"baseline": [], "measure": []}
    phase = "baseline"
    t_samples = 0
    base_rms = base_peak = None
    plug_t0 = None
    settle_hist: list[tuple[float, bool]] = []
    settle_t0 = 0.0
    phase_t0 = 0.0
    status("starting")
    tty = sys.stdin.isatty()
    if a.baseline_from:
        import soundfile as sf
        src = Path(a.baseline_from)
        b, brate = sf.read(src if src.is_file() else src / "baseline.wav", dtype="float32")
        phases["baseline"] = [b]
        phase, settle_t0, settle_hist, plug_t0 = "settle", 0.0, [], 0.0
        say(f"baseline reused from {a.baseline_from} ({len(b) / brate:.0f} s); XLR assumed plugged in; settling")

    try:
        while True:
            try:
                kind, payload = st.q.get(timeout=10)
            except queue.Empty:
                say("!! no audio for 10 s: is the recorder running? (sudo systemctl status deploy on the buoy)")
                continue
            if kind == "EOF":
                say("!! ssh stream ended"); return 1
            if kind == "INFO":
                info = json.loads(payload)
                if "waiting" in info:
                    say("waiting for the recorder: " + info["waiting"]); status("waiting for recorder"); continue
                if rate and info["rate"] != rate:
                    say("!! sample rate changed between files"); return 1
                rate, ch = info["rate"], info["channels"]
                say(f"following {info['file']} ({rate} Hz, {ch} ch, {info['bits']} bit)")
                # deploy.sh resets the gain when it starts, so set it again whenever a new file starts
                set_gain(a.host, a.gain if a.channel == 0 else orig[0], a.gain if a.channel == 1 else right)
                buf = np.zeros(0, dtype=np.float32)   # drop any partial block at a file switch
                continue
            x = np.frombuffer(payload, dtype="<i2").reshape(-1, ch)[:, a.channel].astype(np.float32) / 32768
            buf = np.concatenate([buf, x])
            nblk = int(a.block * rate)
            while len(buf) >= nblk:
                blk, buf = buf[:nblk], buf[nblk:]
                t_samples += nblk
                t = t_samples / rate
                clip = int((np.abs(blk) >= 32767 / 32768).sum())
                y = blk - blk.mean()
                f, p = signal.welch(y, rate, nperseg=8192)
                rms = band_rms(f, p, 10, 20000)
                bands = " | ".join(f"{db(band_rms(f, p, lo, hi)):6.1f}" for lo, hi in BANDS[:4])
                pk = window_peaks(y, int(0.05 * rate))
                line = (f"t={t:6.0f}s {phase:9s} rms {db(rms):6.1f} dBFS  bands[10-100|100-1k|1k-10k|10k-20k] "
                        f"{bands}  peak {db(pk.max()):6.1f}  dc {blk.mean():+.5f}" + (f"  CLIP {clip}" if clip else ""))
                say(line)

                if phase == "baseline":
                    phases["baseline"].append(blk)
                    status(f"baseline {len(phases['baseline']) * a.block:.0f}/{a.baseline:.0f} s - keep the XLR unplugged")
                    if len(phases["baseline"]) * a.block >= a.baseline:
                        bb = np.concatenate(phases["baseline"])
                        bb = bb - bb.mean()
                        base_rms = float(np.sqrt(np.mean(bb ** 2)))
                        base_peak = float(window_peaks(bb, int(0.05 * rate)).max())
                        phase, phase_t0 = "plug", t
                        say("\a")
                        say("=" * 70)
                        say(f"  BASELINE DONE ({db(base_rms):.1f} dBFS rms).  PLUG THE XLR IN NOW.")
                        say(f"  Then mark it: touch {plugged_marker}" + (" (or press Enter)" if tty else "")
                            + (" - or it is auto-detected from the plug-in transient" if a.auto_plug else ""))
                        say("=" * 70)
                        status("PLUG THE XLR IN NOW")
                elif phase == "plug":
                    manual = plugged_marker.exists()
                    if tty and select.select([sys.stdin], [], [], 0)[0]:
                        sys.stdin.readline(); manual = True
                    jump = a.auto_plug and (pk.max() > 4 * base_peak or rms > base_rms * 10 ** (6 / 20) or clip)
                    if jump or manual:
                        plug_t0 = t
                        phase, settle_t0, settle_hist = "settle", t, []
                        say(f">> XLR plug-in {'marked' if manual and not jump else 'detected'} at t={t:.0f}s; settling")
                        status("plugged in - settling, don't touch the jig")
                    elif t - phase_t0 > a.wait:
                        say("!! no plug-in seen; giving up"); status("timed out waiting for plug-in"); return 1
                elif phase == "settle":
                    settle_hist.append((db(rms), bool(clip)))
                    last = settle_hist[-3:]
                    steady = (len(last) == 3 and not any(c for _, c in last)
                              and max(v for v, _ in last) - min(v for v, _ in last) < 1.0)
                    if (steady and t - settle_t0 >= 10) or t - settle_t0 > 90:
                        if not steady:
                            say("!! level did not settle within 90 s; measuring anyway")
                        phase, phase_t0 = "measure", t
                        say(">> settled; measuring")
                elif phase == "measure":
                    phases["measure"].append(blk)
                    status(f"measuring {len(phases['measure']) * a.block:.0f}/{a.measure:.0f} s - don't touch the jig")
                    if len(phases["measure"]) * a.block >= a.measure:
                        report(a, out, rate, gain_db, phases, plug_t0, say, get_gain(a.host))
                        status("DONE - see report.txt")
                        return 0
    finally:
        st.close()
        set_gain(a.host, *orig)
        say(f"ADC gain restored to {orig}")


def report(a, out: Path, rate: int, gain_db: float, phases, plug_t0, say, gain_now) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import soundfile as sf

    res = {}
    for name in ("baseline", "measure"):
        x = np.concatenate(phases[name]); x = x - x.mean()
        sf.write(out / ("connected.wav" if name == "measure" else "baseline.wav"), x, rate, subtype="FLOAT")
        f, p = signal.welch(x, rate, nperseg=1 << 15)
        res[name] = (f, p)
    f, pb = res["baseline"]
    _, pm = res["measure"]

    v_per_fs = FS_VRMS_0DB / np.sqrt(0.5) / 10 ** (gain_db / 20)   # volts at the input per digital unit
    lines = [f"Supply-noise test, channel {a.channel + 1}, gain {gain_db:+.1f} dB, {rate} Hz",
             (f"plug-in at t={plug_t0:.0f}s; gain at end of test {gain_now}" if plug_t0 is not None
              else "re-analysed from saved recordings"), "",
             f"{'band (Hz)':>14} {'baseline':>10} {'connected':>10} {'delta':>7}   connected, approx input-referred",
             f"{'':>14} {'dBFS':>10} {'dBFS':>10} {'dB':>7}"]
    deltas = {}
    for lo, hi in BANDS:
        b, m = band_rms(f, pb, lo, hi), band_rms(f, pm, lo, hi)
        deltas[(lo, hi)] = db(m) - db(b)
        lines.append(f"{f'{lo}-{hi}':>14} {db(b):10.1f} {db(m):10.1f} {db(m) - db(b):7.1f}   "
                     f"{m * v_per_fs * 1e6:8.2f} uV rms")
    lines.append(f"\n(uV figures assume {FS_VRMS_0DB} Vrms full scale at 0 dB gain; treat as rough. "
                 "The LT3042 datasheet output noise is ~0.8 uV rms, 10 Hz-100 kHz.)")

    # Tones: bins well above both the baseline and the connected spectrum's local floor.
    # (mode="nearest": zero padding at the edges made the lowest bins look like tones)
    m = (f >= 5) & (f <= 20000)
    floor_m = median_filter(pm, 101, mode="nearest")
    floor_b = median_filter(pb, 101, mode="nearest")
    excess = 10 * np.log10(pm / np.maximum(floor_b, 1e-30))
    prom = 10 * np.log10(pm / np.maximum(floor_m, 1e-30))
    pk, _ = signal.find_peaks(np.where(m, excess, -99), height=10, distance=3)
    pk = [i for i in pk if prom[i] > 6]
    pk = sorted(pk, key=lambda i: -excess[i])[:20]
    lines.append("\nTones in the connected recording that rose above the baseline:")
    if not pk:
        lines.append("  none (>10 dB above the baseline floor)")
    for i in sorted(pk, key=lambda i: f[i]):
        lvl = np.sqrt(pm[i] * (f[1] - f[0]) * 1.5)   # Hann ENBW
        lines.append(f"  {f[i]:9.1f} Hz  +{excess[i]:5.1f} dB over baseline  {db(lvl):6.1f} dBFS  {label_tone(f[i])}")

    total = deltas[(10, 20000)]
    worst = max(deltas.values())
    if total < 1 and worst < 2 and not pk:
        verdict = "PASS: the supply is indistinguishable from the ADC's own floor at this gain."
    elif worst < 3 and not pk:
        verdict = "MARGINAL: slightly above the ADC floor; repeat to check it is repeatable."
    else:
        verdict = "NOISE FOUND: the supply (or its ground) adds noise above the ADC floor; see bands/tones."
    lines += ["", verdict]
    text = "\n".join(lines)
    (out / "report.txt").write_text(text + "\n")
    np.savetxt(out / "psd.csv", np.column_stack([f, pb, pm]), delimiter=",",
               header="freq_hz,baseline_psd_fs2_per_hz,connected_psd_fs2_per_hz", comments="")

    fig, ax = plt.subplots(figsize=(11, 5))
    ax.semilogx(f[1:], 10 * np.log10(pb[1:]), lw=0.8, label="baseline (XLR unplugged)")
    ax.semilogx(f[1:], 10 * np.log10(pm[1:]), lw=0.8, label="connected (LT3042 output)")
    ax.set_xlim(2, rate / 2); ax.set_xlabel("Hz"); ax.set_ylabel("dBFS/Hz"); ax.grid(True, which="both", alpha=0.3)
    ax.set_title(f"Supply noise, input {a.channel + 1}, gain {gain_db:+.1f} dB"); ax.legend()
    fig.tight_layout(); fig.savefig(out / "psd.png", dpi=120)
    say("\n" + text)
    say(f"\nsaved: {out.resolve()}/{{report.txt, psd.png, psd.csv, baseline.wav, connected.wav}}")


if __name__ == "__main__":
    sys.exit(main())
