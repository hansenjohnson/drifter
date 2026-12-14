import json, sys
from pathlib import Path
import numpy as np
from scipy import signal
from tdoa.analysis import io, timing
S = Path(sys.argv[1]); FS = 44100
ev = [json.loads(l) for l in open(S / "led_phases.jsonl")]
phases = [e for e in ev if "phase" in e]; flashes = np.array([e["flash"] for e in ev if "flash" in e])
files = []
for r in sorted(io.scan(S), key=lambda r: r.number):
    c = timing.file_clock(r, "alsa-ts"); x = np.fromfile(r.wav, "<i2", offset=44)
    x = x[:x.size//2*2].reshape(-1, 2)[:, 0].astype(np.float64) / 32768
    files.append((c, x)); print(r.wav.name, c.method, f"fs {c.fs:.3f}", len(x)/FS, "s")
def cut(t0, t1):
    for c, x in files:
        a, b = int(c.sample(t0)), int(c.sample(t1))
        if a >= 0 and b <= len(x): return x[a:b]
db = lambda p: 10*np.log10(np.asarray(p) + 1e-30)

NP = 1 << 15
psd = {}; lost = []
for p in phases:
    y = cut(p["t0"] + 0.3, p["t1"] - 0.2)
    if y is None: lost.append((p["phase"], p["round"])); continue
    f, P = signal.welch(y - y.mean(), FS, nperseg=NP, average="median")
    psd.setdefault(p["phase"], {})[p["round"]] = P
print("phases spanning a file boundary, dropped:", lost)
bands = [(10, 50), (50, 400), (400, 1000), (1000, 4000), (4000, 10000), (10000, 20000)]
df = f[1]
def bl(P, b): m = (f >= b[0]) & (f < b[1]); return db(P[m].sum()*df)
print("\nlevel in dBFS, off; then difference from off in the same round: mean +- standard error (dB)")
print(f"{'band':>12} {'off':>7} " + " ".join(f"{k:>14}" for k in ("green", "white", "flash", "dim")))
for b in bands:
    row = f"{b[0]:>5}-{b[1]:<6} {np.mean([bl(P,b) for P in psd['off'].values()]):7.1f} "
    for k in ("green", "white", "flash", "dim"):
        d = [bl(psd[k][r], b) - bl(psd["off"][r], b) for r in psd[k] if r in psd["off"]]
        row += f" {np.mean(d):+6.2f} +-{np.std(d, ddof=1)/np.sqrt(len(d)):4.2f}"
    print(row)
print("\nspread of off between rounds (dB):", [f"{b[0]}-{b[1]}: {np.std([bl(P,b) for P in psd['off'].values()]):.2f}" for b in bands])
avg = {k: np.mean(list(v.values()), 0) for k, v in psd.items()}
print("\nlines that rise with the LED (each round's phase vs the same round's off; consistent in all rounds)")
for k in ("green", "white", "flash", "dim"):
    rs = [r for r in psd[k] if r in psd["off"]]
    d = np.array([db(psd[k][r]) - db(psd["off"][r]) for r in rs])
    t = d.mean(0) / (d.std(0, ddof=1)/np.sqrt(len(rs)) + 0.3)
    i = np.flatnonzero((d.mean(0) > 4) & (d.min(0) > 0) & (t > 5) & (f > 5) & (f < 20000))
    groups = np.split(i, np.flatnonzero(np.diff(i) > 4) + 1) if i.size else []
    out = [g[np.argmax(avg[k][g])] for g in groups]
    out = sorted(out, key=lambda j: -d.mean(0)[j])
    print(f"{k}: {len(out)}", "; ".join(f"{f[j]:.1f} Hz +{d.mean(0)[j]:.1f} dB ({db(avg[k][j]*df):.0f} dBFS)" for j in out[:14]))
# average over flashes, aligned to the logged on-time; control: same gaps, shifted by random amounts into 'off' phases
pre, post = int(.1*FS), int(.25*FS); offs = [p for p in phases if p["phase"] == "off"]; rng = np.random.default_rng(1)
def stack(ts, sos):
    out = []
    for c, x in files:
        y = signal.sosfiltfilt(sos, x - x.mean())
        for s in c.sample(ts):
            s = int(round(float(s)))
            if pre <= s < len(y) - post: out.append(y[s-pre:s+post])
    return np.array(out)
print(f"\n{len(flashes)} flashes, on for {np.diff(flashes).mean()*1e3:.1f} ms. Averaged click, peak in dBFS within 0-130 ms (control: random times, LED off; 20 draws)")
res = {}
for b in [(20, 400), (400, 4000), (4000, 20000)]:
    sos = signal.butter(4, b, "band", fs=FS, output="sos")
    a = stack(flashes[:, 0], sos); n = len(a); m = a.mean(0)
    win = slice(pre, pre + int(.13*FS)); ctl = []
    pool = stack(np.concatenate([rng.uniform(p["t0"]+.5, p["t1"]-.6, 400) for p in offs]), sos)
    for _ in range(20): ctl.append(np.abs(pool[rng.choice(len(pool), n, replace=False)].mean(0)[win]).max())
    single = np.sqrt(np.mean(a**2))
    print(f"  {b[0]}-{b[1]} Hz: n={n} flash {2*db(np.abs(m[win]).max())/1:.1f}  control {2*db(np.mean(ctl)):.1f} (max {2*db(max(ctl)):.1f})  at {np.abs(m[win]).argmax()/FS*1e3:.1f} ms; ordinary noise rms {2*db(single):.1f}")
    res[b] = m
np.savez(S / "res.npz", f=f, **{f"psd_{k}": v for k, v in avg.items()}, **{f"click_{b[0]}": m for b, m in res.items()})
import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
fig, ax = plt.subplots(3, 1, figsize=(11, 11))
for k, c in (("dim", "tab:orange"), ("white", "0.5"), ("green", "tab:green"), ("flash", "tab:blue"), ("off", "k")):
    ax[0].semilogx(f[1:], db(avg[k][1:]), color=c, lw=.6, label=k)
    if k != "off": ax[1].semilogx(f[1:], db(avg[k][1:]) - db(avg["off"][1:]), color=c, lw=.6, label=k)
ax[0].set(xlim=(10, 2e4), ylabel="dBFS/Hz"); ax[0].legend(); ax[1].set(xlim=(10, 2e4), ylabel="dB vs off", xlabel="Hz"); ax[1].grid(alpha=.3)
tt = (np.arange(pre+post)-pre)/FS*1e3
for b, m in res.items(): ax[2].plot(tt, m*32768, lw=.7, label=f"{b[0]}-{b[1]} Hz")
ax[2].axvspan(0, 100, alpha=.1); ax[2].legend(); ax[2].set(xlabel="ms from flash on", ylabel="mean over flashes, counts")
fig.tight_layout(); fig.savefig(S / "led_noise.png", dpi=90)
