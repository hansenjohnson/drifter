import sys, io as _io, contextlib
src = open(sys.argv[1] + "/analyse.py").read().split("\nNP = 1 << 15")[0]
with contextlib.redirect_stdout(_io.StringIO()): exec(src)
seg = {}
for p in phases:
    y = cut(p["t0"]+.3, p["t1"]-.2)
    if y is not None: seg[p["phase"], p["round"]] = (p["t0"], y - y.mean())
t00 = phases[0]["t0"]
print("level per phase in time order, dBFS: 70-190 Hz excluding 1 Hz around n x 60, and at the bumps")
def band(y, a, b):
    f, P = signal.welch(y, FS, nperseg=1<<15); m = (f>=a)&(f<b); return db(P[m].sum()*f[1])
print(f"{'t(s)':>5} {'phase':>6} rnd  80-95  120-135  165-180  200-400")
for (k, r), (t, y) in sorted(seg.items(), key=lambda z: z[1][0]):
    print(f"{t-t00:5.0f} {k:>6} {r}   " + "  ".join(f"{band(y,*b):6.1f}" for b in ((80,95),(120,135),(165,180),(200,400))))
# paired, robust: median over rounds of dim - off, and how many rounds agree
for k in ("dim", "white", "green", "flash"):
    rs = [r for r in range(8) if (k,r) in seg and ("off",r) in seg]
    out = []
    for b in ((80,95),(120,135),(165,180),(200,400)):
        d = [band(seg[k,r][1],*b)-band(seg["off",r][1],*b) for r in rs]; out.append(f"{b[0]}-{b[1]}: median {np.median(d):+.2f}, {sum(x>0 for x in d)}/{len(d)} up")
    print(k, "|", "; ".join(out))
# fine lines: spectrum at several resolutions; each line's level against off and its neighbours
print("\nnarrow lines in LED phases, median over rounds, >= 5 dB above both off and neighbouring bins, 20 Hz-22 kHz")
from scipy.ndimage import median_filter
for res in (0.1, 0.5, 2.0, 10.0):
    N = int(FS/res); M = {}
    for k in ("off","green","white","dim"):
        M[k] = np.median([signal.welch(seg[k,r][1], FS, nperseg=min(N, len(seg[k,r][1])), nfft=N)[1] for r in range(8) if (k,r) in seg], 0)
    f = np.fft.rfftfreq(N, 1/FS); txt = []
    for k in ("green","white","dim"):
        base = median_filter(M[k], 41); i = np.flatnonzero((db(M[k])-db(M["off"])>5)&(db(M[k])-db(base)>5)&(f>20)&(f<22000))
        txt.append(f"{k}: {len(i)} " + " ".join(f"{f[j]:.1f}" for j in i[:8]))
    print(f"  {res} Hz:", " | ".join(txt))
# smallest PWM-like tone we would have found: add one to the 'off' phases, same criterion (0.5 Hz resolution)
N = int(FS/.5); f = np.fft.rfftfreq(N, 1/FS); offs = [seg["off",r][1] for r in range(8) if ("off",r) in seg]
W = lambda ys: np.median([signal.welch(y, FS, nperseg=N)[1] for y in ys], 0); O = W(offs)
print("\ndetectable tone (dBFS rms):", end=" ")
for f0 in (100, 150, 250, 430, 1000, 3000, 8000):
    for lev in np.arange(-125, -50, 1.0):
        T = W([y + np.sqrt(2)*10**(lev/20)*np.sin(2*np.pi*f0*np.arange(len(y))/FS) for y in offs]); j = int(round(f0/.5))
        if db(T[j])-db(O[j]) > 5 and db(T[j])-db(np.median(T[j-20:j+21])) > 5: break
    print(f"{f0} Hz {lev:.0f}", end="; ")
# click average, weighting each flash by the quietness of its own surroundings
print("\n\nflash click, inverse-variance weighted")
rng = np.random.default_rng(2)
def wavg(ts, sos):
    a = []
    for c, x in files:
        y = signal.sosfiltfilt(sos, x-x.mean())
        for s in c.sample(ts):
            s = int(round(float(s)))
            if s-4410 >= 0 and s+11025 < len(y): a.append(y[s-4410:s+11025])
    a = np.array(a); w = 1/a.var(1); return (a*w[:,None]).sum(0)/w.sum()
op = [p for p in phases if p["phase"]=="off"]
for b in ((20,60),(60,200),(200,400),(400,4000),(4000,20000)):
    sos = signal.butter(4, b, "band", fs=FS, output="sos"); pk = lambda m: 20*np.log10(np.abs(m[4410:4410+5733]).max())
    z = pk(wavg(flashes[:,0], sos)); c = [pk(wavg(np.concatenate([rng.uniform(p["t0"]+.5,p["t1"]-.6,38) for p in op]), sos)) for _ in range(30)]
    print(f"  {b[0]}-{b[1]} Hz: flash {z:.1f} dBFS, control {np.mean(c):.1f} (range {min(c):.1f} to {max(c):.1f})")
