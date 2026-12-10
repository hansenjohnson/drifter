"""Simulate drifter recordings of a sound from a known position, for developing and testing TDOA.

Each simulated drifter (a Receiver) records the sound from one or more Sources over a direct path and,
optionally, a surface and a bottom reflection, with spherical spreading. Every arrival time is known
exactly, so cross-correlation and localization can be checked against the truth.

The background noise is either white or real: FieldNoise takes random stretches of field recordings
(tdoa.analysis.io), the "semi-synthetic" mode. Their timing doesn't matter, as they only supply noise.

Timing errors are simulated as well. Each receiver's clock can be offset (clock_offset_s: the unit's
clock minus GPS time, so a sound is stamped that much late) and its sample rate can be off
(clock_ppm: the ADC really samples at fs * (1 + ppm 1e-6) while the unit assumes fs). Reported
(GPS) positions get Gaussian jitter of gps_sigma_m.

Coordinates are local metres: x east, y north, z depth (positive down). to_local / to_latlon convert.
Times are seconds on a GPS time axis; by default the recording starts at t0 = 0.

Sound speed defaults to 1500 m/s; cold water is slower (about 1450 m/s near 5 C), so pass it in.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
from scipy import signal

from ..common import testcalls
from .io import Recording, read_wav, scan, wav_info

EARTH_R = 6371008.8
DEFAULT_ORIGIN = (41.79, -70.27)  # Cape Cod Bay, where the CCB 2026 drifters were


# --- geometry -------------------------------------------------------------------------------------

def to_local(latlon: tuple[float, float], origin: tuple[float, float]) -> tuple[float, float]:
    """(lat, lon) -> (x east, y north) metres from origin (equirectangular; fine over a few km)."""
    lat0 = math.radians(origin[0])
    x = EARTH_R * math.cos(lat0) * math.radians(latlon[1] - origin[1])
    y = EARTH_R * math.radians(latlon[0] - origin[0])
    return x, y


def to_latlon(xy: tuple[float, float], origin: tuple[float, float]) -> tuple[float, float]:
    """Inverse of to_local."""
    lat0 = math.radians(origin[0])
    lat = origin[0] + math.degrees(xy[1] / EARTH_R)
    lon = origin[1] + math.degrees(xy[0] / (EARTH_R * math.cos(lat0)))
    return lat, lon


def line(n: int, spacing: float) -> list[tuple[float, float]]:
    """n points along x, centred on the origin."""
    return [((i - (n - 1) / 2) * spacing, 0.0) for i in range(n)]


def triangle(spacing: float) -> list[tuple[float, float]]:
    """Equilateral triangle with the given side, centred on the origin."""
    r = spacing / math.sqrt(3)
    return [(r * math.cos(a), r * math.sin(a)) for a in np.radians([90, 210, 330])]


def grid(nx: int, ny: int, spacing: float) -> list[tuple[float, float]]:
    """nx x ny grid, centred on the origin."""
    return [((i - (nx - 1) / 2) * spacing, (j - (ny - 1) / 2) * spacing) for j in range(ny) for i in range(nx)]


def random_drift(n: int, radius: float, rng: np.random.Generator) -> list[tuple[float, float]]:
    """n points uniformly spread over a disc."""
    r = radius * np.sqrt(rng.random(n))
    a = 2 * np.pi * rng.random(n)
    return [(float(x), float(y)) for x, y in zip(r * np.cos(a), r * np.sin(a))]


@dataclass
class Receiver:
    name: str                              # unit id, e.g. "2" (FieldNoise draws from that unit's files)
    pos: tuple[float, float, float]        # x, y, depth (m)
    clock_offset_s: float = 0.0            # unit clock minus GPS time
    clock_ppm: float = 0.0                 # ADC sample-rate error
    gps_sigma_m: float = 0.0               # 1-sigma error per horizontal axis of the reported position


def receivers_at(xy: list[tuple[float, float]], depth: float = 2.0, names: list[str] | None = None,
                 **kw) -> list[Receiver]:
    names = names or [str(i + 1) for i in range(len(xy))]
    return [Receiver(n, (float(x), float(y), depth), **kw) for n, (x, y) in zip(names, xy)]


# --- source signals --------------------------------------------------------------------------------

@dataclass
class CallShape:
    """A synthetic call from tdoa.common.testcalls, evaluated analytically (exact at any delay)."""
    kind: str = "upcall"
    duration: float = 0.0
    f0: float = 0.0
    f1: float = 0.0

    def __post_init__(self):
        if self.kind not in testcalls.KINDS:
            raise ValueError(f"unknown call kind {self.kind!r}; choose from {', '.join(testcalls.KINDS)}")
        d, f0, f1 = testcalls.DEFAULTS[self.kind]
        self.duration = self.duration or d
        self.f0 = self.f0 or f0
        self.f1 = self.f1 or (self.f0 if self.kind == "tone" else f1)

    @property
    def band(self) -> tuple[float, float]:
        """Band the SNR is measured in: the fundamental's range, with some margin."""
        if self.kind in ("gunshot", "sperm_click", "click_train"):
            return self.f0, self.f1
        if self.kind == "humpback":
            return self.f0 - 60, self.f0 + 60
        lo, hi = sorted((self.f0, self.f1))
        return 0.8 * lo, 1.2 * hi

    def evaluate(self, tau: np.ndarray) -> np.ndarray:
        return testcalls.waveform(self.kind, tau, self.duration, self.f0, self.f1)

    def describe(self) -> dict:
        return {"type": "call", **asdict(self)}


def sinc_interp(x: np.ndarray, fs: float, t: np.ndarray, half: int = 32, beta: float = 8.0) -> np.ndarray:
    """Band-limited value of samples x (x[0] at t = 0) at arbitrary times t, by Kaiser-windowed sinc.

    Zero outside the clip (plus the filter's half-width)."""
    t = np.asarray(t, dtype=np.float64)
    out = np.zeros(t.shape)
    k = np.arange(-half + 1, half + 1)
    for s in range(0, t.size, 16384):
        u = t.ravel()[s:s + 16384] * fs
        idx = np.floor(u).astype(np.int64)[:, None] + k
        d = u[:, None] - idx
        w = np.sinc(d) * np.i0(beta * np.sqrt(np.clip(1 - (d / half) ** 2, 0, None))) / np.i0(beta)
        valid = (idx >= 0) & (idx < x.size)
        out.ravel()[s:s + 16384] = (w * np.where(valid, x[np.clip(idx, 0, x.size - 1)], 0)).sum(axis=1)
    return out


def energy_band(x: np.ndarray, fs: float, frac: float = 0.9) -> tuple[float, float]:
    """Smallest centred band (by cumulative spectrum) holding frac of x's energy."""
    f, p = signal.periodogram(x, fs)
    c = np.cumsum(p) / max(p.sum(), 1e-30)
    lo = f[np.searchsorted(c, (1 - frac) / 2)]
    hi = f[min(np.searchsorted(c, 1 - (1 - frac) / 2), f.size - 1)]
    return float(max(lo, 1.0)), float(max(hi, lo + 1.0))


@dataclass
class ClipShape:
    """A real recorded sound, band-passed and faded at the edges, evaluated by sinc interpolation."""
    x: np.ndarray
    fs: float
    band: tuple[float, float] | None = None   # None = the band holding 90% of the clip's energy
    label: str = ""

    def __post_init__(self):
        x = np.asarray(self.x, dtype=np.float64)
        x = x - x.mean()
        if self.band is None:
            self.band = energy_band(x, self.fs)
        x = bandpass(x, self.fs, self.band)
        n = x.size
        ramp = max(1, min(int(0.1 * n), int(0.05 * self.fs)))
        w = np.ones(n)
        w[:ramp] = 0.5 - 0.5 * np.cos(np.pi * np.arange(ramp) / ramp)
        w[n - ramp:] = w[:ramp][::-1]
        x = x * w
        self.x = x / (np.abs(x).max() or 1.0)  # unit peak, like CallShape

    @property
    def duration(self) -> float:
        return self.x.size / self.fs

    def evaluate(self, tau: np.ndarray) -> np.ndarray:
        return sinc_interp(self.x, self.fs, tau)

    def describe(self) -> dict:
        return {"type": "clip", "label": self.label, "fs": self.fs, "band": list(self.band),
                "duration": self.duration}


def read_clip(path: str | os.PathLike, start_s: float, end_s: float,
              band: tuple[float, float] | None = None) -> ClipShape:
    """Cut [start_s, end_s) seconds of a wav file (channel 1) into a ClipShape."""
    fs = wav_info(path).fs
    x, fs = read_wav(path, start=int(round(start_s * fs)), stop=int(round(end_s * fs)))
    return ClipShape(x, fs, band, label=f"{Path(path).name}:{start_s}:{end_s}")


@dataclass
class Source:
    pos: tuple[float, float, float]        # x, y, depth (m)
    t_emit: float                          # GPS time the sound starts at the source
    shape: CallShape | ClipShape = field(default_factory=CallShape)
    snr_db: float | None = None            # in-band SNR at the nearest receiver (needs noise)
    level_db: float = -20.0                # otherwise: direct-path peak (dBFS) at the nearest receiver


@dataclass
class Propagation:
    sound_speed: float = testcalls.SOUND_SPEED
    surface: bool = False                  # add the surface reflection
    surface_coeff: float = -0.95
    water_depth: float | None = None       # add the bottom reflection (m)
    bottom_coeff: float = 0.5

    def paths(self, src: tuple[float, float, float]) -> list[tuple[str, tuple[float, float, float], float]]:
        """(name, image source position, reflection coefficient) for each path."""
        x, y, z = src
        out = [("direct", (x, y, z), 1.0)]
        if self.surface:
            out.append(("surface", (x, y, -z), self.surface_coeff))
        if self.water_depth is not None:
            out.append(("bottom", (x, y, 2 * self.water_depth - z), self.bottom_coeff))
        return out


# --- noise -----------------------------------------------------------------------------------------

def bandpass(x: np.ndarray, fs: float, band: tuple[float, float], order: int = 4) -> np.ndarray:
    lo, hi = band
    hi = min(hi, 0.45 * fs)
    sos = signal.butter(order, [max(lo, 1.0), hi], btype="bandpass", fs=fs, output="sos")
    return signal.sosfiltfilt(sos, x)


@dataclass
class WhiteNoise:
    rms: float = 0.002

    def __call__(self, unit: str, n: int, fs: float, rng: np.random.Generator) -> tuple[np.ndarray, dict]:
        return self.rms * rng.standard_normal(n), {"type": "white", "rms": self.rms}


@dataclass
class FieldNoise:
    """Random stretches of real recordings as background noise.

    Each receiver draws from its own unit's files when there are any (matched by Receiver.name), otherwise
    from all of them. Stretches overlapping a detection of one of avoid_kinds (from a tdoa-detect CSV) are
    skipped, so the background doesn't already hold calls.

    Field noise levels vary a lot (the 2026-04-20 recordings span about -87 to -27 dBFS in 80-240 Hz, by unit
    and time; unit 1 is quiet throughout), so a random draw gives every drifter a different, arbitrary noise
    level. level_db scales each stretch so its RMS in level_band (default: whole band) is level_db dBFS,
    keeping its spectral character but making levels comparable. Use the call's band: below 20 Hz the
    recordings are dominated by wave motion, which would otherwise set the scaling."""
    recordings: list[Recording]
    detections: list[dict] = field(default_factory=list)
    avoid_kinds: tuple[str, ...] = ("upcall",)
    pad_s: float = 2.0
    tries: int = 200
    level_db: float | None = None
    level_band: tuple[float, float] | None = None
    exclude_units: tuple[str, ...] = ()       # units whose files aren't used (unit 1 on 2026-04-20: dead hydrophone?)

    def __post_init__(self):
        self.recordings = [r for r in self.recordings if r.unit not in self.exclude_units]
        if not self.recordings:
            raise ValueError("no recordings left after excluding units " + ", ".join(self.exclude_units))

    @classmethod
    def from_dir(cls, root: str | os.PathLike, detections_csv: str | os.PathLike | None = None, **kw) -> FieldNoise:
        recs = scan(root)
        if not recs:
            raise ValueError(f"no recordings found under {root}")
        dets = []
        if detections_csv:
            from .pipeline import read_csv
            dets = read_csv(detections_csv)
        return cls(recs, dets, **kw)

    def _busy(self, rec: Recording, fs: float) -> list[tuple[int, int]]:
        pad = int(self.pad_s * fs)
        return [(int(d["start"]) - pad, int(d["end"]) + pad) for d in self.detections
                if d.get("file") == rec.stem and d.get("kind") in self.avoid_kinds]

    def __call__(self, unit: str, n: int, fs: float, rng: np.random.Generator) -> tuple[np.ndarray, dict]:
        pool = [r for r in self.recordings if r.unit == unit] or self.recordings
        for _ in range(self.tries):
            rec = pool[rng.integers(len(pool))]
            info = rec.info()
            if info.fs != fs:
                raise ValueError(f"{rec.wav} is {info.fs} Hz; the simulation runs at {fs} Hz")
            if info.n_frames < n:
                continue
            i = int(rng.integers(info.n_frames - n + 1))
            if any(i < b and i + n > a for a, b in self._busy(rec, fs)):
                continue
            x, _ = rec.read(i, i + n)
            x = x.astype(np.float64) - x.mean()
            info = {"type": "field", "file": str(rec.wav), "start": i,
                    "rms_db": 10 * math.log10(np.mean(x ** 2) + 1e-30)}
            if self.level_db is not None:
                ref = bandpass(x, fs, self.level_band) if self.level_band else x
                x *= 10 ** (self.level_db / 20) / math.sqrt(np.mean(ref ** 2) + 1e-30)
                info["scaled_to_db"] = self.level_db
                info["level_band"] = list(self.level_band) if self.level_band else None
            return x, info
        raise ValueError(f"no free stretch of {n / fs:.1f} s found in unit {unit}'s recordings")


# --- simulation ------------------------------------------------------------------------------------

@dataclass
class Arrival:
    source: int
    receiver: str
    path: str
    range_m: float
    toa: float          # true GPS arrival time of the sound's start
    toa_unit: float     # the time the unit's own clock gives that arrival (t0 + sample / fs)
    sample: float       # fractional sample index of the arrival in the unit's audio
    gain: float         # amplitude of this path (unit-peak call x gain = received waveform)


@dataclass
class Scene:
    fs: int
    t0: float
    duration: float
    receivers: list[Receiver]
    sources: list[Source]
    propagation: Propagation
    seed: int | None
    reported_pos: dict[str, tuple[float, float, float]]
    audio: dict[str, np.ndarray]
    clean: dict[str, np.ndarray]           # signal only, without noise
    arrivals: list[Arrival]
    noise_info: dict[str, list[dict]]

    def arrival(self, receiver: str, source: int = 0, path: str = "direct") -> Arrival:
        return next(a for a in self.arrivals if a.receiver == receiver and a.source == source and a.path == path)

    def tdoa(self, source: int = 0, apparent: bool = False) -> np.ndarray:
        """Direct-path time differences, tdoa[i, j] = toa_i - toa_j (receivers in order).

        apparent=True uses the times the units' clocks give, i.e. what a perfect estimator would measure."""
        t = np.array([getattr(self.arrival(r.name, source), "toa_unit" if apparent else "toa")
                      for r in self.receivers])
        return t[:, None] - t[None, :]

    def truth(self) -> dict:
        return {
            "fs": self.fs, "t0": self.t0, "duration": self.duration, "seed": self.seed,
            "propagation": asdict(self.propagation),
            "receivers": [asdict(r) | {"reported_pos": list(self.reported_pos[r.name])} for r in self.receivers],
            "sources": [{"pos": list(s.pos), "t_emit": s.t_emit, "snr_db": s.snr_db, "level_db": s.level_db,
                         "shape": s.shape.describe()} for s in self.sources],
            "arrivals": [asdict(a) for a in self.arrivals],
            "tdoa": [self.tdoa(i).tolist() for i in range(len(self.sources))],
            "tdoa_apparent": [self.tdoa(i, apparent=True).tolist() for i in range(len(self.sources))],
            "noise": self.noise_info,
        }

    def save(self, out_dir: str | os.PathLike) -> list[Path]:
        """Write unit<name>.wav (16-bit, like the drifters) and truth.json. Returns the paths written."""
        import soundfile as sf
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        paths = []
        for r in self.receivers:
            x = self.audio[r.name]
            if np.abs(x).max() >= 1.0:
                print(f"warning: unit {r.name} clips (peak {np.abs(x).max():.2f}); lower --snr or --level")
            p = out / f"unit{r.name}.wav"
            sf.write(p, np.clip(x, -1, 32767 / 32768), self.fs, subtype="PCM_16")
            paths.append(p)
        p = out / "truth.json"
        p.write_text(json.dumps(self.truth(), indent=1))
        return paths + [p]


    def save_drifter(self, out_dir: str | os.PathLike, origin: tuple[float, float] = DEFAULT_ORIGIN,
                     file_s: float = 300.0, deployment: str = "dep_01") -> list[Path]:
        """Write the recordings the way the drifters do, so io.scan, tdoa-detect and tdoa-events read them.

        unit<name>/<deployment>/NNN-UNIT<name>-YYYY-MM-DD_HHMMSS.{wav,log,gps}, split every file_s seconds
        (gapless, like recorder.py). File names and mtimes follow each unit's own clock, so the "mtime"
        clock reproduces the simulated clock error exactly. The .gps files hold 1 Hz position fixes at the
        reported positions (to_latlon around origin) but no PPS records. Also writes truth.json."""
        import soundfile as sf
        from datetime import datetime, timezone
        out = Path(out_dir)
        paths = []
        per = max(1, int(round(file_s * self.fs)))
        for r in self.receivers:
            d = out / f"unit{r.name}" / deployment
            d.mkdir(parents=True, exist_ok=True)
            lat, lon = to_latlon(self.reported_pos[r.name][:2], origin)
            x = np.clip(self.audio[r.name], -1, 32767 / 32768)
            for k, i0 in enumerate(range(0, x.size, per), 1):
                part = x[i0:i0 + per]
                t_start = self.t0 + i0 / self.fs          # the unit's own clock reading
                t_end = t_start + part.size / self.fs
                name = datetime.fromtimestamp(math.floor(t_start), timezone.utc).strftime("%Y-%m-%d_%H%M%S")
                stem = d / f"{k:03d}-UNIT{r.name}-{name}"
                sf.write(stem.with_suffix(".wav"), part, self.fs, subtype="PCM_16")
                stem.with_suffix(".log").write_text(
                    f"## Log for files beginning at: {name} ##\n    UNIT_ID={r.name}\n"
                    f"    SAMPLE_RATE={self.fs}\n    LOCAL_TIMEZONE=UTC\n    SIMULATED=1\n")
                fixes = []
                for t in range(math.ceil(t_start), math.floor(t_end) + 1):
                    ts = datetime.fromtimestamp(t, timezone.utc)
                    fixes.append(f"$GNRMC,{ts:%H%M%S}.000,A,{_nmea(lat, 2, 'NS')},{_nmea(lon, 3, 'EW')},"
                                 f"0.0,0.0,{ts:%d%m%y},,,A*00\n")
                stem.with_suffix(".gps").write_text("".join(fixes))
                wav = stem.with_suffix(".wav")
                ns = int(round(t_end * 1e9))
                os.utime(wav, ns=(ns, ns))
                paths += [wav, stem.with_suffix(".log"), stem.with_suffix(".gps")]
        p = out / "truth.json"
        p.write_text(json.dumps(self.truth() | {"origin": list(origin)}, indent=1))
        return paths + [p]


def _nmea(deg: float, digits: int, hemis: str) -> str:
    """Decimal degrees -> NMEA (d)ddmm.mmmmmm,H."""
    a = abs(deg)
    d = int(a)
    return f"{d:0{digits}d}{(a - d) * 60:09.6f},{hemis[0] if deg >= 0 else hemis[1]}"


def load_truth(path: str | os.PathLike) -> dict:
    return json.loads(Path(path).read_text())


def _dist(a, b) -> float:
    return math.dist(a, b)


def _sample_times(n0: int, n1: int, fs: float, t0: float, r: Receiver) -> np.ndarray:
    """True GPS times of unit samples [n0, n1)."""
    return (t0 - r.clock_offset_s) + np.arange(n0, n1) / (fs * (1 + r.clock_ppm * 1e-6))


def _sample_of(t: float, fs: float, t0: float, r: Receiver) -> float:
    return (t - (t0 - r.clock_offset_s)) * fs * (1 + r.clock_ppm * 1e-6)


def simulate(receivers: list[Receiver], sources: list[Source], duration: float, fs: int = 44100,
             t0: float = 0.0, noise=None, propagation: Propagation | None = None,
             seed: int | None = None) -> Scene:
    """Render every receiver's recording of the sources. noise: None, WhiteNoise, FieldNoise or similar."""
    prop = propagation or Propagation()
    rng = np.random.default_rng(seed)
    n = int(round(duration * fs))
    c = prop.sound_speed

    reported = {}
    for r in receivers:
        dx, dy = rng.normal(0, r.gps_sigma_m, 2) if r.gps_sigma_m else (0.0, 0.0)
        reported[r.name] = (r.pos[0] + float(dx), r.pos[1] + float(dy), r.pos[2])

    noises, noise_info = {}, {}
    for r in receivers:
        if noise is None:
            noises[r.name] = np.zeros(n)
            noise_info[r.name] = [{"type": "none"}]
        else:
            noises[r.name], info = noise(r.name, n, fs, rng)
            noise_info[r.name] = [info]

    clean = {r.name: np.zeros(n) for r in receivers}
    arrivals: list[Arrival] = []
    margin = 64 / fs  # the sinc interpolator's reach
    for si, s in enumerate(sources):
        ref = min(receivers, key=lambda r: _dist(r.pos, s.pos))
        unscaled, arr_s = {}, []
        for r in receivers:
            y = np.zeros(n)
            for path, img, coeff in prop.paths(s.pos):
                rng_m = _dist(img, r.pos)
                toa = s.t_emit + rng_m / c
                k = _sample_of(toa, fs, t0, r)
                arr_s.append(Arrival(si, r.name, path, rng_m, toa, t0 + k / fs, k, coeff / rng_m))
                a = max(0, int(math.floor(_sample_of(toa - margin, fs, t0, r))))
                b = min(n, int(math.ceil(_sample_of(toa + s.shape.duration + margin, fs, t0, r))) + 1)
                if b > a:
                    y[a:b] += (coeff / rng_m) * s.shape.evaluate(_sample_times(a, b, fs, t0, r) - toa)
            unscaled[r.name] = y

        # scale so the nearest receiver gets the requested in-band SNR, or direct-path peak level
        d_ref = next(a for a in arr_s if a.receiver == ref.name and a.path == "direct")
        if s.snr_db is not None:
            if noise is None:
                raise ValueError("snr_db needs noise; use level_db for a noise-free scene")
            band = s.shape.band
            p_noise = np.mean(bandpass(noises[ref.name], fs, band) ** 2)
            i0 = max(0, int(d_ref.sample))
            i1 = min(n, int(d_ref.sample + s.shape.duration * fs))
            if i1 <= i0:
                raise ValueError(f"source {si} arrives outside the recording at receiver {ref.name}")
            p_sig = np.mean(bandpass(unscaled[ref.name], fs, band)[i0:i1] ** 2)
            scale = math.sqrt(p_noise * 10 ** (s.snr_db / 10) / max(p_sig, 1e-30))
        else:
            scale = 10 ** (s.level_db / 20) / d_ref.gain
        for a in arr_s:
            a.gain *= scale
        for r in receivers:
            clean[r.name] += scale * unscaled[r.name]
        arrivals += arr_s

    audio = {r.name: (clean[r.name] + noises[r.name]).astype(np.float32) for r in receivers}
    return Scene(fs, t0, duration, receivers, sources, prop, seed, reported, audio, clean, arrivals, noise_info)


# --- plotting --------------------------------------------------------------------------------------

def plot_scene(scene: Scene, out: str | os.PathLike, fmax: float | None = None) -> None:
    """Stacked spectrograms, one per receiver, with the true arrivals marked (direct solid, echoes dashed)."""
    from .plot import _spec, plt
    fmax = fmax or max(500.0, 1.5 * max(s.shape.band[1] for s in scene.sources))
    fig, axes = plt.subplots(len(scene.receivers), 1, figsize=(14, 2.2 * len(scene.receivers)),
                             sharex=True, squeeze=False)
    for ax, r in zip(axes[:, 0], scene.receivers):
        f, t, S = _spec(scene.audio[r.name].astype(np.float64), scene.fs, fmax,
                        max(1, int(scene.fs // (2.5 * fmax))))
        ax.pcolormesh(t, f, S, vmin=0, vmax=25, shading="auto", cmap="magma", rasterized=True)
        for a in scene.arrivals:
            if a.receiver == r.name:
                ax.axvline(a.sample / scene.fs, color="#00e5ff", lw=1, ls="-" if a.path == "direct" else "--")
        ax.set(ylabel=f"unit {r.name}\nHz", ylim=(0, fmax))
    axes[-1, 0].set_xlabel("Time in recording (s)")
    fig.tight_layout()
    fig.savefig(out, dpi=80)
    plt.close(fig)


# --- command line ----------------------------------------------------------------------------------

def _floats(s: str) -> list[float]:
    return [float(v) for v in s.split(",")]


def _per_unit(s: str | None, n: int) -> list[float]:
    if not s:
        return [0.0] * n
    v = _floats(s)
    if len(v) == 1:
        return v * n
    if len(v) != n:
        raise SystemExit(f"expected 1 or {n} comma-separated values, got {s!r}")
    return v


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="tdoa-sim", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("drifters")
    g.add_argument("--layout", choices=("line", "triangle", "grid", "random"), default="triangle")
    g.add_argument("--n", type=int, default=3, help="number of drifters (line, random; grid is n x n)")
    g.add_argument("--spacing", type=float, default=500.0, help="m (random: disc radius)")
    g.add_argument("--receivers", help="explicit positions 'x,y;x,y;...' (m), overrides --layout")
    g.add_argument("--names", help="unit names, comma-separated (default 1..n)")
    g.add_argument("--depth", type=float, default=2.0, help="hydrophone depth (m)")
    g.add_argument("--gps-sigma", type=float, default=0.0, help="reported-position error, 1 sigma per axis (m)")
    g.add_argument("--clock-offset", help="clock offset per unit (s), one value or comma-separated")
    g.add_argument("--clock-ppm", help="sample-rate error per unit (ppm), one value or comma-separated")
    g = ap.add_argument_group("source")
    g.add_argument("--source", action="append", default=[], help="x,y,depth (m); repeat for several")
    g.add_argument("--t-emit", type=float, default=5.0, help="first source's emission time, s after --t0; others follow every --gap s")
    g.add_argument("--gap", type=float, default=5.0)
    g.add_argument("--kind", choices=testcalls.KINDS, default="upcall")
    g.add_argument("--call-duration", type=float, default=0.0)
    g.add_argument("--f0", type=float, default=0.0)
    g.add_argument("--f1", type=float, default=0.0)
    g.add_argument("--clip", help="PATH:START:END[:FLO:FHI] - a real sound cut from a wav instead of --kind")
    g.add_argument("--snr", type=float, help="in-band SNR (dB) at the nearest drifter")
    g.add_argument("--level", type=float, default=-20.0, help="peak dBFS at the nearest drifter when no --snr")
    g = ap.add_argument_group("noise and propagation")
    g.add_argument("--noise-dir", help="field recordings to take background noise from")
    g.add_argument("--detections", help="tdoa-detect CSV; noise stretches near its upcalls are skipped")
    g.add_argument("--exclude-units", default="",
                   help="units whose recordings aren't used as noise, comma-separated (2026-04-20: unit 1's "
                        "hydrophone was probably not working)")
    g.add_argument("--noise-level", type=float,
                   help="scale each field-noise stretch to this RMS (dBFS) in the call's band, so every "
                        "drifter's noise is comparable (field noise levels vary by 50 dB)")
    g.add_argument("--white", type=float, default=0.002, help="white noise RMS when no --noise-dir (0 = none)")
    g.add_argument("--sound-speed", type=float, default=testcalls.SOUND_SPEED)
    g.add_argument("--surface", action="store_true", help="add the surface reflection")
    g.add_argument("--water-depth", type=float, help="add the bottom reflection")
    g.add_argument("--bottom-coeff", type=float, default=0.5)
    g = ap.add_argument_group("output")
    g.add_argument("--duration", type=float, default=20.0)
    g.add_argument("--fs", type=int, default=44100)
    g.add_argument("--seed", type=int)
    g.add_argument("--out", required=True)
    g.add_argument("--plot", action="store_true", help="also write spectrograms.png")
    g.add_argument("--t0", type=float, default=0.0,
                   help="GPS time (POSIX s) the recordings start at; use a real date with --drifter-files")
    g.add_argument("--drifter-files", action="store_true",
                   help="write drifter-format folders (wav/log/gps per unit, like the real drifters) so "
                        "tdoa-detect and tdoa-events can run on the scene, instead of unit<N>.wav")
    g.add_argument("--file-s", type=float, default=300.0, help="file length with --drifter-files (s)")
    g.add_argument("--origin", default=f"{DEFAULT_ORIGIN[0]},{DEFAULT_ORIGIN[1]}",
                   help="lat,lon of x = y = 0, for the positions in --drifter-files")
    a = ap.parse_args(argv)

    rng = np.random.default_rng(a.seed)
    if a.receivers:
        xy = [tuple(_floats(p)) for p in a.receivers.split(";")]
    elif a.layout == "line":
        xy = line(a.n, a.spacing)
    elif a.layout == "triangle":
        xy = triangle(a.spacing)
    elif a.layout == "grid":
        xy = grid(a.n, a.n, a.spacing)
    else:
        xy = random_drift(a.n, a.spacing, rng)
    names = a.names.split(",") if a.names else None
    rx = receivers_at(xy, a.depth, names, gps_sigma_m=a.gps_sigma)
    for r, off, ppm in zip(rx, _per_unit(a.clock_offset, len(rx)), _per_unit(a.clock_ppm, len(rx))):
        r.clock_offset_s, r.clock_ppm = off, ppm

    if a.clip:
        parts = a.clip.rsplit(":", 4) if a.clip.count(":") >= 4 else a.clip.rsplit(":", 2)
        band = (float(parts[3]), float(parts[4])) if len(parts) == 5 else None
        shape = read_clip(parts[0], float(parts[1]), float(parts[2]), band)
    else:
        shape = CallShape(a.kind, a.call_duration, a.f0, a.f1)
    srcs = [Source(tuple(_floats(p)), a.t_emit + i * a.gap, shape, a.snr, a.level)
            for i, p in enumerate(a.source or ["0,0,10"])]

    if a.noise_dir:
        noise = FieldNoise.from_dir(a.noise_dir, a.detections, level_db=a.noise_level, level_band=shape.band,
                                     exclude_units=tuple(u for u in a.exclude_units.split(",") if u))
    else:
        noise = WhiteNoise(a.white) if a.white > 0 else None
    prop = Propagation(a.sound_speed, a.surface, water_depth=a.water_depth, bottom_coeff=a.bottom_coeff)

    srcs = [dataclasses.replace(src, t_emit=src.t_emit + a.t0) for src in srcs]
    scene = simulate(rx, srcs, a.duration, a.fs, t0=a.t0, noise=noise, propagation=prop, seed=a.seed)
    if a.drifter_files:
        written = scene.save_drifter(a.out, tuple(_floats(a.origin)), a.file_s)
        print(f"wrote {len(written) - 1} files under {a.out} and {written[-1]}")
    else:
        for p in scene.save(a.out):
            print(p)
    if a.plot:
        p = Path(a.out) / "spectrograms.png"
        plot_scene(scene, p)
        print(p)
    names = [r.name for r in rx]
    for si in range(len(srcs)):
        td = scene.tdoa(si)
        print(f"source {si}: true TDOA vs unit {names[0]} (ms): "
              + ", ".join(f"{n}={1e3 * td[i, 0]:+.3f}" for i, n in enumerate(names[1:], 1)))


if __name__ == "__main__":
    main()
