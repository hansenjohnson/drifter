"""Synthetic test calls mixed into the live stream at scheduled GPS times (numpy only; runs on the Pi).

The shapes are rough stand-ins for real calls, in their frequency ranges and durations, for testing
reception, detection and TDOA end to end without whales:

  upcall    North Atlantic right whale upcall: 100 -> 200 Hz in 1 s, slightly curved, 2nd harmonic
  gunshot   right whale gunshot: ~20 ms broadband pulse (80 Hz - 3 kHz)
  fin       fin whale 20 Hz pulse: 23 -> 17 Hz in 1 s
  humpback  humpback song unit: ~350 Hz harmonic tone with vibrato, 1.5 s
  tone      steady tone (default 1 kHz), e.g. a beep every second to hear the stream drop out
  chirp     linear sweep f0 -> f1
  rw_downsweep  right whale downsweep: 200 -> 100 Hz in 1 s, 2nd harmonic
  rw_moan   right whale moan: tonal 110 -> 130 Hz over 1.5 s, slow 3 Hz wobble, 4 harmonics
  sperm_click   sperm whale click: ~0.2 ms broadband pulse (2-15 kHz) and 3 decaying sub-pulses 4 ms apart
  click_train   sperm clicks every ~0.7 s (fixed small jitter) for 4 s

Each call is defined in continuous time, so it can be evaluated at the exact GPS times of the
stream's samples: every buoy places its occurrences at the same instants, plus an optional delay
(the sound's travel time from a pretend source position) to simulate a real source for TDOA.
Calls are faded in and out over 10% of their length (at most 50 ms) to avoid clicks.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import lru_cache

import numpy as np

KINDS = ("upcall", "gunshot", "fin", "humpback", "tone", "chirp", "rw_downsweep", "rw_moan", "sperm_click",
         "click_train")
DEFAULTS = {  # kind: (duration s, f0 Hz, f1 Hz)
    "upcall": (1.0, 100.0, 200.0),
    "gunshot": (0.02, 80.0, 3000.0),
    "fin": (1.0, 23.0, 17.0),
    "humpback": (1.5, 350.0, 350.0),
    "tone": (0.5, 1000.0, 1000.0),
    "chirp": (2.0, 100.0, 1000.0),
    "rw_downsweep": (1.0, 200.0, 100.0),
    "rw_moan": (1.5, 110.0, 130.0),
    "sperm_click": (0.015, 2000.0, 15000.0),
    "click_train": (4.0, 2000.0, 15000.0),
}
IMPULSIVE = ("gunshot", "sperm_click", "click_train")  # no fade in/out
CLICK_INTERVAL_S = 0.7
CLICK_JITTER_S = (0.0, 0.021, -0.013, 0.008, -0.024, 0.017, -0.006, 0.012, -0.019, 0.004)  # repeats
SOUND_SPEED = 1500.0  # m/s in seawater


def _sweep_phase(tau: np.ndarray, d: float, f0: float, f1: float, p: float = 1.0) -> np.ndarray:
    """Phase (cycles) of f(t) = f0 + (f1 - f0) (t/d)^p."""
    return f0 * tau + (f1 - f0) * d * (tau / d) ** (p + 1) / (p + 1)


def _click(t: np.ndarray, f0: float, f1: float) -> np.ndarray:
    """A sperm whale click from t = 0: a short broadband pulse and three decaying sub-pulses 4 ms apart."""
    fs = np.geomspace(f0, f1, 10)
    y = np.zeros_like(t)
    for k, a in enumerate((1.0, 0.5, 0.25, 0.12)):
        tk = t - 0.004 * k
        on = tk >= 0
        tk = np.where(on, tk, 0.0)
        y += a * on * sum(np.sin(2 * np.pi * f * tk + 1.3 * i) for i, f in enumerate(fs)) * np.exp(-tk / 2e-4)
    return y


def _raw(kind: str, t: np.ndarray, d: float, f0: float, f1: float) -> np.ndarray:
    if kind == "rw_downsweep":
        ph = _sweep_phase(t, d, f0, f1, p=0.8)
        y = np.sin(2 * np.pi * ph) + 0.25 * np.sin(4 * np.pi * ph)
    elif kind == "rw_moan":
        ph = _sweep_phase(t, d, f0, f1) + (3.0 / (2 * np.pi * 1.5)) * (1 - np.cos(2 * np.pi * 1.5 * t))
        y = sum(a * np.sin(2 * np.pi * k * ph) for k, a in ((1, 1.0), (2, 0.5), (3, 0.3), (4, 0.15)))
    elif kind == "sperm_click":
        y = _click(t, f0, f1)
    elif kind == "click_train":
        y = np.zeros_like(t)
        for n in range(int(d / CLICK_INTERVAL_S) + 1):
            tn = n * CLICK_INTERVAL_S + CLICK_JITTER_S[n % len(CLICK_JITTER_S)]
            if 0 <= tn < d - 0.015:
                near = np.abs(t - tn - 0.008) < 0.012  # only evaluate around each click
                if near.any():
                    y[near] += _click(t[near] - tn, f0, f1)
    elif kind == "upcall":
        ph = _sweep_phase(t, d, f0, f1, p=1.3)  # rises a little faster towards the end
        y = np.sin(2 * np.pi * ph) + 0.3 * np.sin(4 * np.pi * ph)
    elif kind == "chirp":
        y = np.sin(2 * np.pi * _sweep_phase(t, d, f0, f1))
    elif kind == "fin":
        y = np.sin(2 * np.pi * _sweep_phase(t, d, f0, f1))
    elif kind == "humpback":
        ph = f0 * t + (40.0 / (2 * np.pi * 4.0)) * (1 - np.cos(2 * np.pi * 4.0 * t))  # +-40 Hz vibrato at 4 Hz
        y = sum(a * np.sin(2 * np.pi * k * ph) for k, a in ((1, 1.0), (2, 0.6), (3, 0.35), (4, 0.2), (5, 0.1)))
    elif kind == "gunshot":
        # damped sinusoids spread log-evenly from f0 to f1: a broadband, deterministic click
        fs = np.geomspace(f0, f1, 12)
        y = sum(np.sin(2 * np.pi * f * t + 1.7 * i) for i, f in enumerate(fs)) * np.exp(-t / (d / 4))
    elif kind == "tone":
        y = np.sin(2 * np.pi * f0 * t)
    else:
        raise ValueError(f"unknown call kind {kind!r}; choose from {', '.join(KINDS)}")
    ramp = min(0.1 * d, 0.05)
    if kind not in IMPULSIVE and ramp > 0:
        y = y * np.clip(t / ramp, 0, 1) * np.clip((d - t) / ramp, 0, 1)
    return y


@lru_cache(maxsize=64)
def _peak(kind: str, d: float, f0: float, f1: float) -> float:
    return float(np.abs(_raw(kind, np.arange(0, d, 1 / 96000.0), d, f0, f1)).max()) or 1.0


def waveform(kind: str, tau: np.ndarray, duration: float, f0: float, f1: float) -> np.ndarray:
    """Unit-peak call shape at times tau (s) since its start; zero outside [0, duration)."""
    tau = np.asarray(tau, dtype=np.float64)
    inside = (tau >= 0) & (tau < duration)
    y = _raw(kind, np.where(inside, tau, 0.0), duration, f0, f1)
    return np.where(inside, y / _peak(kind, duration, f0, f1), 0.0)


@dataclass
class TestSchedule:
    """Occurrences of one test call at GPS times start + n * period (+ delay)."""
    kind: str = "upcall"
    start: float = 0.0          # GPS time (POSIX s) of the first occurrence (before any delay)
    period: float = 0.0         # s between occurrence starts; 0 = once
    count: int = 0              # number of occurrences; 0 = unlimited (with a period)
    duration: float = 0.0       # 0 = the kind's default
    f0: float = 0.0
    f1: float = 0.0
    level_db: float = -20.0     # peak level (dBFS) of the injected call
    delay_s: float = 0.0        # fixed extra delay for this buoy
    source: tuple[float, float] | None = None  # pretend source (lat, lon): adds distance / sound speed
    sound_speed: float = SOUND_SPEED

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown call kind {self.kind!r}; choose from {', '.join(KINDS)}")
        d, f0, f1 = DEFAULTS[self.kind]
        self.duration = self.duration or d
        self.f0 = self.f0 or f0
        self.f1 = self.f1 or (self.f0 if self.kind == "tone" else f1)
        if self.period and self.period < self.duration:
            raise ValueError(f"period {self.period} s is shorter than the call ({self.duration} s)")
        if self.source is not None:
            self.source = (float(self.source[0]), float(self.source[1]))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TestSchedule":
        d = dict(d)
        if d.get("source") is not None:
            d["source"] = tuple(d["source"])
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def delay(self, position: tuple[float, float] | None) -> float | None:
        """This buoy's delay; None when a source position is set but the buoy's position is unknown."""
        if self.source is None:
            return self.delay_s
        if position is None:
            return None
        return self.delay_s + distance_m(position, self.source) / self.sound_speed

    def render(self, t: np.ndarray, position: tuple[float, float] | None = None) -> np.ndarray:
        """The scheduled calls at GPS times t (sorted), in full-scale units."""
        out = np.zeros(np.shape(t))
        delay = self.delay(position)
        if delay is None or len(t) == 0:
            return out
        t0 = self.start + delay
        lo, hi = float(t[0]) - t0, float(t[-1]) - t0
        if hi < 0:
            return out
        if self.period > 0:
            first = max(0, math.floor((lo - self.duration) / self.period) + 1)
            last = math.floor(hi / self.period)
            if self.count:
                last = min(last, self.count - 1)
            ns = range(first, last + 1)
        else:
            ns = range(0, 1) if lo < self.duration else range(0)
        amp = 10 ** (self.level_db / 20)
        for n in ns:
            out += waveform(self.kind, np.asarray(t) - (t0 + n * self.period), self.duration, self.f0, self.f1)
        return amp * out

    def describe(self) -> str:
        what = f"{self.kind} {self.duration:g} s, {self.f0:g}" + (f"->{self.f1:g}" if self.f1 != self.f0 else "") + " Hz"
        when = "once" if not self.period else f"every {self.period:g} s" + (f" x{self.count}" if self.count else "")
        extra = f", source {self.source[0]:.5f},{self.source[1]:.5f}" if self.source else ""
        return f"{what} at {self.level_db:g} dBFS, {when}{extra}"


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between (lat, lon) points in metres (as tdoa.analysis.session.distance_m)."""
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(h))


# --- schedule file and command line ------------------------------------------------

DEFAULT_FILE = "/home/admin/drifter/testcall.json"  # read by stream_tx (tdoa.drifter.tx --testcall-file)


def load_schedule(path: str) -> TestSchedule | None:
    try:
        with open(path) as f:
            return TestSchedule.from_dict(json.load(f))
    except FileNotFoundError:
        return None


def save_schedule(path: str, sched: TestSchedule | None) -> None:
    """Write (or with None, remove) the schedule file atomically; stream_tx picks it up within a second."""
    if sched is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(sched.to_dict(), f)
    os.replace(tmp, path)


def next_start(sched: TestSchedule, now: float) -> float | None:
    """GPS time of the next occurrence (before this buoy's delay), or None if all are over."""
    if now <= sched.start:
        return sched.start
    if not sched.period:
        return None
    n = math.ceil((now - sched.start) / sched.period)
    return None if sched.count and n >= sched.count else sched.start + n * sched.period


def parse_when(s: str, now: float) -> float:
    """'+SECONDS' from now, 'HH:MM[:SS]' UTC (next such time), an ISO date-time (UTC), or POSIX seconds
    (what --hosts sends, so every buoy gets the same absolute time)."""
    if s.startswith("+"):
        return math.ceil(now + float(s[1:]))
    if re.fullmatch(r"\d{9,}(\.\d*)?", s):
        return float(s)
    if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", s):
        parts = [int(x) for x in s.split(":")] + [0]
        day = datetime.fromtimestamp(now, timezone.utc).replace(hour=parts[0], minute=parts[1], second=parts[2],
                                                                microsecond=0)
        t = day.timestamp()
        return t if t > now else t + 86400
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _ssh_target(host: str) -> str:
    """admin@host, adding .local for bare names that have no ~/.ssh/config entry (as push.sh does)."""
    if "@" in host:
        return host
    if "." not in host and ":" not in host:
        out = subprocess.run(["ssh", "-G", host], capture_output=True, text=True).stdout
        if f"hostname {host}\n" in out:
            host += ".local"
    return f"admin@{host}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tdoa-testcall", formatter_class=argparse.RawDescriptionHelpFormatter,
                                 description="Schedule synthetic test calls in the buoys' live streams.",
                                 epilog="""examples:
  tdoa-testcall upcall --at 16:30 --every 60 --hosts drifter2,drifter3   # an upcall a minute on both
  tdoa-testcall tone --freq 600 --duration 0.3 --every 1 --hosts drifter3  # a beep a second: hear dropouts
  tdoa-testcall gunshot --every 10 --source 43.6690,-70.2570 --hosts drifter2,drifter3  # pretend source: real TDOAs
  tdoa-testcall --clear --hosts drifter2,drifter3""")
    ap.add_argument("kind", nargs="?", choices=KINDS)
    ap.add_argument("--at", default="+10", help="first call: +SECONDS, HH:MM[:SS] UTC, or ISO time (default +10)")
    ap.add_argument("--every", type=float, default=0.0, help="repeat period (s); 0 = once")
    ap.add_argument("--count", type=int, default=0, help="number of calls with --every (default: until cleared)")
    ap.add_argument("--duration", type=float, default=0.0, help="call length (s); default per kind")
    ap.add_argument("--freq", type=float, help="tone frequency (Hz), or the start frequency of a sweep")
    ap.add_argument("--f0", type=float, default=0.0, help="start frequency (Hz)")
    ap.add_argument("--f1", type=float, default=0.0, help="end frequency (Hz)")
    ap.add_argument("--level", type=float, default=-20.0, help="peak level (dBFS), default -20")
    ap.add_argument("--delay-ms", type=float, default=0.0, help="extra delay for these buoys (ms)")
    ap.add_argument("--source", help="pretend source LAT,LON: each buoy adds its travel time from there")
    ap.add_argument("--sound-speed", type=float, default=SOUND_SPEED)
    ap.add_argument("--clear", action="store_true", help="stop test calls")
    ap.add_argument("--show", action="store_true", help="print the current schedule")
    ap.add_argument("--file", default=DEFAULT_FILE, help="schedule file stream_tx watches")
    ap.add_argument("--hosts", help="comma-separated buoys to run this on over ssh (from the laptop)")
    a = ap.parse_args(argv)
    if not (a.kind or a.clear or a.show):
        ap.error("give a call kind, --clear or --show")
    now = time.time()

    if a.hosts:
        args = ["--file", a.file]
        if a.clear:
            args.append("--clear")
        elif a.show:
            args.append("--show")
        else:
            # one absolute start time for every buoy, so their calls line up
            args += [a.kind, "--at", f"{parse_when(a.at, now):.3f}"]
            for opt, v in (("--every", a.every), ("--count", a.count), ("--duration", a.duration),
                           ("--freq", a.freq), ("--f0", a.f0), ("--f1", a.f1), ("--level", a.level),
                           ("--delay-ms", a.delay_ms), ("--source", a.source), ("--sound-speed", a.sound_speed)):
                if v not in (None, 0, 0.0, ""):
                    args += [opt, str(v)]
        remote = "PYTHONPATH=/home/admin/drifter/py python3 -m tdoa.common.testcalls " + shlex.join(args)
        rc = 0
        for h in a.hosts.split(","):
            r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", _ssh_target(h), remote],
                               capture_output=True, text=True)
            print(f"{h}: {(r.stdout + r.stderr).strip() or ('ok' if r.returncode == 0 else 'failed')}")
            rc |= r.returncode
        return rc

    if a.clear:
        save_schedule(a.file, None)
        print("test calls cleared")
        return 0
    if a.show:
        s = load_schedule(a.file)
        nxt = next_start(s, now) if s else None
        print("no test calls scheduled" if s is None else
              s.describe() + (f"; next {datetime.fromtimestamp(nxt, timezone.utc):%Y-%m-%d %H:%M:%S} UTC" if nxt
                              else "; all done"))
        return 0
    f0 = a.f0 or (a.freq or 0.0)
    f1 = a.f1 or (a.freq if a.kind == "tone" and a.freq else 0.0)
    src = tuple(float(x) for x in a.source.split(",")) if a.source else None
    s = TestSchedule(a.kind, parse_when(a.at, now), a.every, a.count, a.duration, f0, f1, a.level,
                     a.delay_ms * 1e-3, src, a.sound_speed)
    save_schedule(a.file, s)
    print(f"{s.describe()}; first {datetime.fromtimestamp(s.start, timezone.utc):%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
